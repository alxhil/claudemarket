"""Discord market bot.

Listens for commands via the gateway and posts replies through an
incoming Discord *webhook* (giving them a custom name/avatar).
Requires a bot token AND a webhook URL.

    !price NVDA
    !price AAPL MSFT TSLA      # up to 5 at once
    !randomfact               # a random trivia fact
    !soccer                   # upcoming US (MLS) matches

Setup: see README.md.
"""

from __future__ import annotations

import asyncio
import datetime
import os
from zoneinfo import ZoneInfo

import discord
from discord.ext import tasks
from dotenv import load_dotenv

import momentum
import strategy
import tracker
from facts import NoFactAvailable, get_random_fact
from concurrent.futures import ThreadPoolExecutor

from market import Quote, TickerNotFound, get_quote
from movers import MoversUnavailable, get_movers
from odds import american
from soccer import NoMatchesAvailable, get_upcoming_matches
from stats import StatsPreview, StatsUnavailable, get_stats_preview
import toxicity
from technicals import Review, ReviewUnavailable, compute_review
from technicals import TickerNotFound as ReviewTickerNotFound
from timing import TimingCall, compute_timing

load_dotenv()

BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN")
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")
COMMAND_PREFIX = os.environ.get("COMMAND_PREFIX", "!price")
TRENDERS_COMMAND = os.environ.get("TRENDERS_COMMAND", "!trenders")
FACT_COMMAND = os.environ.get("FACT_COMMAND", "!randomfact")
SOCCER_COMMAND = os.environ.get("SOCCER_COMMAND", "!soccer")
WORLDCUP_COMMAND = os.environ.get("WORLDCUP_COMMAND", "!worldcup")
STATS_COMMAND = os.environ.get("STATS_COMMAND", "!stats")
STRATEGY_COMMAND = os.environ.get("STRATEGY_COMMAND", "!strategy")
REVIEW_COMMAND = os.environ.get("REVIEW_COMMAND", "!review")
SIGNAL_COMMAND = os.environ.get("SIGNAL_COMMAND", "!signal")
TRACKER_COMMAND = os.environ.get("TRACKER_COMMAND", "!tracker")
TOXIC_COMMAND = os.environ.get("TOXIC_COMMAND", "!toxic")
MOMENTUM_COMMAND = os.environ.get("MOMENTUM_COMMAND", "!momentum")
HELP_COMMAND = os.environ.get("HELP_COMMAND", "!help")
TRACKER_INTERVAL_MIN = int(os.environ.get("TRACKER_INTERVAL_MIN", "10"))
PERSPECTIVE_API_KEY = os.environ.get("PERSPECTIVE_API_KEY", "")
TOXIC_DEFAULT_COUNT = 20
TOXIC_MAX_COUNT = 25  # Perspective free tier is ~1 msg/sec
TOXIC_HISTORY_SCAN = 1000  # how far back to look for the user's messages

MARKET_TZ = ZoneInfo("America/New_York")
SIGNAL_WEEKDAY = 4  # Friday
# Shortly after the 4:00pm ET close (Yahoo needs a few minutes to settle).
SIGNAL_TIME = datetime.time(hour=16, minute=15, tzinfo=MARKET_TZ)
# Month-end momentum run: after the close, with two later retries in case
# Yahoo hasn't settled the closing bars yet.
MOMENTUM_TIMES = [
    datetime.time(hour=16, minute=20, tzinfo=MARKET_TZ),
    datetime.time(hour=17, minute=30, tzinfo=MARKET_TZ),
    datetime.time(hour=19, minute=30, tzinfo=MARKET_TZ),
]
ODDS_API_KEY = os.environ.get("ODDS_API_KEY")
WEBHOOK_USERNAME = os.environ.get("WEBHOOK_USERNAME", "Market Bot")
MAX_TICKERS = 5
SOCCER_LIMIT = 3
SOCCER_TEAM_LIMIT = 5

GREEN = 0x2ECC71
RED = 0xE74C3C
GREY = 0x95A5A6
BLUE = 0x5865F2
SOCCER_GREEN = 0x1A7F37
WORLDCUP_GOLD = 0xC8A24B
BRAND_CORAL = 0xD97757

COMPETITIONS = {
    "mls": {
        "title": "Upcoming MLS matches",
        "competition": "Major League Soccer",
        "league": "usa.1",
        "odds_sport": "soccer_usa_mls",
        "color": SOCCER_GREEN,
        "hint": "Try a club name like `Seattle`, `LA Galaxy`, or `Miami`.",
    },
    "worldcup": {
        "title": "Upcoming World Cup matches",
        "competition": "FIFA World Cup",
        "league": "fifa.world",
        "odds_sport": "soccer_fifa_world_cup",
        "color": WORLDCUP_GOLD,
        "hint": "Try a country like `Brazil`, `France`, or `USA`.",
    },
}

intents = discord.Intents.default()
intents.message_content = True  # required to read command text
client = discord.Client(intents=intents)


def build_embed(q: Quote) -> discord.Embed:
    sign = "+" if q.change >= 0 else ""
    color = GREEN if q.change > 0 else RED if q.change < 0 else GREY

    title = q.symbol if not q.name else f"{q.symbol} — {q.name}"

    embed = discord.Embed(title=title, color=color)
    embed.add_field(name="Price", value=f"{q.price:,.2f} {q.currency}", inline=True)
    embed.add_field(
        name="Change",
        value=f"{sign}{q.change:,.2f} ({sign}{q.change_percent:.2f}%)",
        inline=True,
    )
    embed.add_field(name="Prev close", value=f"{q.previous_close:,.2f}", inline=True)
    if q.exchange:
        embed.set_footer(text=f"{q.exchange} · Yahoo Finance")
    return embed


def error_embed(symbol: str) -> discord.Embed:
    return discord.Embed(
        title=f"{symbol} not found",
        description="No market data for that ticker. Check the symbol and try again.",
        color=GREY,
    )


def _mover_lines(rows: list) -> str:
    if not rows:
        return "No data"
    out = []
    for m in rows:
        pct = f"{m.change_percent:+.2f}%" if m.change_percent is not None else "n/a"
        price = f"${m.price:,.2f}" if m.price is not None else "n/a"
        name = m.name or ""
        if len(name) > 22:
            name = name[:21] + "…"
        out.append(f"`{pct:>8}`  **{m.symbol}**  {price}  {name}".rstrip())
    return "\n".join(out)


def movers_embed() -> discord.Embed:
    gainers, losers = get_movers(count=5)
    embed = discord.Embed(title="Today's market movers", color=BLUE)
    embed.add_field(name="Top gainers", value=_mover_lines(gainers), inline=False)
    embed.add_field(name="Top losers", value=_mover_lines(losers), inline=False)
    embed.set_footer(text="US markets · data via Yahoo Finance")
    return embed


def fact_embed() -> discord.Embed:
    fact = get_random_fact()
    embed = discord.Embed(
        title="Random fact",
        description=fact.text,
        color=BLUE,
    )
    embed.set_footer(text=f"via {fact.source}")
    return embed


def _odds_line(m) -> str:
    if not m.odds:
        return "Odds not yet posted"
    o = m.odds
    book = f"   ({o.book})" if o.book else ""
    return (
        f"{m.home} {american(o.home_ml)}   "
        f"Draw {american(o.draw_ml)}   "
        f"{m.away} {american(o.away_ml)}{book}"
    )


def _match_field_value(m) -> str:
    if m.is_live:
        detail = m.status_detail or "Live"
        head = f"LIVE · {detail}"
        if m.venue:
            head += f" · {m.venue}"
        hs = m.home_score if m.home_score is not None else "0"
        as_ = m.away_score if m.away_score is not None else "0"
        return f"{head}\n{m.home} {hs} – {as_} {m.away}"
    header = f"{m.when_str()} · {m.venue}" if m.venue else m.when_str()
    return f"{header}\n{_odds_line(m)}"


def fixtures_embed(cfg: dict, team: str | None = None) -> discord.Embed:
    limit = SOCCER_TEAM_LIMIT if team else SOCCER_LIMIT
    matches = get_upcoming_matches(
        limit=limit,
        team=team,
        league=cfg["league"],
        odds_sport=cfg["odds_sport"],
        odds_api_key=ODDS_API_KEY,
    )
    embed = discord.Embed(color=cfg["color"])

    if not matches:
        embed.title = cfg["title"]
        if team:
            embed.description = f"No upcoming matches found for **{team}**.\n{cfg['hint']}"
        else:
            embed.description = "No upcoming matches found right now."
        return embed

    if team:
        label = matches[0].team_label(team) or team
        embed.title = f"{label} — upcoming matches"
    else:
        embed.title = cfg["title"]

    for m in matches:
        embed.add_field(
            name=f"{m.home}  vs  {m.away}",
            value=_match_field_value(m),
            inline=False,
        )

    tail = "odds via The Odds API" if ODDS_API_KEY else "set ODDS_API_KEY for odds"
    embed.set_footer(text=f"{cfg['competition']} · fixtures via ESPN · {tail}")
    return embed


def _form_value(f) -> str:
    if not f.games:
        return "No recent stats available"

    def pct(x):
        return f"{x:.1f}%" if x is not None else "n/a"

    corners = f"{f.corners:.1f}/g" if f.corners is not None else "n/a"
    return (
        f"Passing  {pct(f.pass_pct)}\n"
        f"Possession  {pct(f.possession)}\n"
        f"Corners  {corners}"
    )


def stats_embed(preview: StatsPreview) -> discord.Embed:
    m = preview.match
    embed = discord.Embed(title=f"{m.home}  vs  {m.away}", color=BLUE)

    if m.is_live:
        detail = m.status_detail or "Live"
        header = (
            f"{preview.league_label} · LIVE {detail} · "
            f"{m.home} {m.home_score} – {m.away_score} {m.away}"
        )
    else:
        header = f"{preview.league_label} · {m.when_str()}"
    if m.venue:
        header += f" · {m.venue}"
    embed.description = header

    embed.add_field(name=m.home, value=_form_value(preview.home_form), inline=True)
    embed.add_field(name=m.away, value=_form_value(preview.away_form), inline=True)

    if preview.last_meeting:
        lm = preview.last_meeting
        comp = f"  ({lm.competition})" if lm.competition else ""
        value = f"{lm.date:%b %d, %Y} — {lm.summary}{comp}"
    else:
        value = "No previous meeting on record"
    embed.add_field(name="Last meeting", value=value, inline=False)

    embed.set_footer(text="Team averages over recent games · data via ESPN")
    return embed


def help_embed() -> discord.Embed:
    commands = [
        (f"{COMMAND_PREFIX} <ticker>", "Live stock price and today's gain/loss (up to 5 tickers)."),
        (TRENDERS_COMMAND, "Today's top 5 stock gainers and losers."),
        (FACT_COMMAND, "A random trivia fact."),
        (f"{SOCCER_COMMAND} [team]", "Upcoming MLS matches with odds; add a club to filter."),
        (f"{WORLDCUP_COMMAND} [team]", "Upcoming FIFA World Cup matches with odds; add a country to filter."),
        (f"{STATS_COMMAND} <team>", "Match preview: passing, possession, corners, and last head-to-head."),
        (f"{STRATEGY_COMMAND} <sub>", "Weekly QQQ trend signal — enable, disable, status, or check."),
        (f"{REVIEW_COMMAND} <ticker>", "Technical review: trend, momentum, RSI, MACD — with a Buy/Hold/Sell read."),
        (f"{SIGNAL_COMMAND} <ticker>", "Timing call: buy now, buy the dip, take profits, or sell — with price levels."),
        (f"{TRACKER_COMMAND} <ticker>", "Alert here when a ticker's signal changes (checked every 10 min). Also: remove, list."),
        (MOMENTUM_COMMAND, "12-1 momentum strategy: current holdings. Also: enable, disable, status, preview."),
        (f"{TOXIC_COMMAND} @user [n]", "Score a user's recent chat 1-100 for toxicity (Perspective API)."),
        (HELP_COMMAND, "Show this list of commands."),
    ]
    embed = discord.Embed(
        title="ClaudeMarket — commands",
        description="Markets, trivia, and soccer, right in your channel.",
        color=BRAND_CORAL,
    )
    for usage, desc in commands:
        embed.add_field(name=usage, value=desc, inline=False)
    embed.set_footer(text="Data via Yahoo Finance, ESPN, The Odds API")
    return embed


def next_signal_run() -> datetime.datetime:
    now = datetime.datetime.now(MARKET_TZ)
    target = now.replace(
        hour=SIGNAL_TIME.hour, minute=SIGNAL_TIME.minute, second=0, microsecond=0
    )
    days_ahead = (SIGNAL_WEEKDAY - now.weekday()) % 7
    if days_ahead == 0 and now >= target:
        days_ahead = 7
    return target + datetime.timedelta(days=days_ahead)


def signal_embed(sig: strategy.Signal, *, dry_run: bool) -> discord.Embed:
    risk_on = sig.target == strategy.RISK_ASSET
    if sig.action == "HOLD":
        title = f"Hold {sig.target}"
    elif sig.action == "ENTER":
        title = f"Enter {sig.target}"
    else:
        title = f"Switch: sell {sig.previous}, buy {sig.target}"

    if risk_on:
        desc = "Risk-on — QQQ closed at least 1% above its 200-day average."
    elif sig.in_band:
        desc = (
            "QQQ is within 1% of its 200-day average — holding the current "
            "position (hysteresis band)."
        )
    else:
        desc = "Risk-off — QQQ closed more than 1% below its 200-day average."

    embed = discord.Embed(
        title=("[preview] " if dry_run else "") + title,
        description=desc,
        color=GREEN if risk_on else GREY,
    )
    embed.add_field(name="QQQ close", value=f"{sig.close:,.2f}", inline=True)
    embed.add_field(name="200-day SMA", value=f"{sig.sma200:,.2f}", inline=True)
    embed.add_field(name="Distance", value=f"{sig.distance_pct:+.1f}%", inline=True)
    if sig.defensive_scores:
        ranked = sorted(sig.defensive_scores.items(), key=lambda kv: -kv[1])
        embed.add_field(
            name="Defensive momentum (3/6/12-mo blend)",
            value="\n".join(f"{s}  {v:+.2%}" for s, v in ranked)
            + f"\n{strategy.CASH_ASSET} is the fallback if none are positive",
            inline=False,
        )
    footer = f"QQQ trend strategy · close of {sig.as_of} · signal, not financial advice"
    if dry_run:
        footer += " · dry run, state unchanged"
    embed.set_footer(text=footer)
    return embed


def review_embed(r: Review) -> discord.Embed:
    color = GREEN if r.verdict == "Buy" else RED if r.verdict == "Sell" else GREY
    title = r.symbol if not r.name else f"{r.symbol} — {r.name}"
    embed = discord.Embed(
        title=f"{title} · technical review",
        description=(
            f"**Verdict: {r.verdict.upper()}**  (score {r.score:+.2f}, "
            f"from {len(r.points)} indicators)\n"
            f"{r.price:,.2f} {r.currency} · close of {r.as_of}"
        ),
        color=color,
    )
    marks = {1: "+", -1: "−", 0: "·"}
    lines = [f"`{marks[p.vote]}`  **{p.label}** — {p.detail}" for p in r.points]
    embed.add_field(name="Signals", value="\n".join(lines), inline=False)
    embed.add_field(
        name="How to read it",
        value="`+` bullish · `−` bearish · `·` neutral — verdict is the average vote",
        inline=False,
    )
    embed.set_footer(
        text="Automated indicator summary · data via Yahoo Finance · not financial advice"
    )
    return embed


def timing_embed(t: TimingCall) -> discord.Embed:
    if t.call.startswith("BUY"):
        color = GREEN
    elif t.call in ("SELL NOW", "SELL / AVOID"):
        color = RED
    elif t.call == "TAKE PROFITS":
        color = WORLDCUP_GOLD
    else:
        color = GREY

    title = t.symbol if not t.name else f"{t.symbol} — {t.name}"
    embed = discord.Embed(
        title=title,
        description=(
            f"**{t.call}** — {t.detail}\n"
            f"{t.price:,.2f} {t.currency} · {t.regime}, {t.state} · close of {t.as_of}"
        ),
        color=color,
    )
    embed.add_field(name="Why", value="\n".join(f"• {r}" for r in t.reasons), inline=False)
    levels = []
    if t.buy_zone:
        levels.append(f"Dip-buy zone:  {t.buy_zone}")
    if t.profit_zone:
        levels.append(f"Profit zone:  {t.profit_zone}")
    if t.trend_line:
        levels.append(f"Trend line:  {t.trend_line}")
    if levels:
        embed.add_field(name="Levels", value="\n".join(levels), inline=False)
    embed.set_footer(
        text="Automated timing signal · data via Yahoo Finance · not financial advice"
    )
    return embed


async def handle_signal(channel, arg_str: str = "") -> None:
    args = arg_str.strip().split()
    if not args:
        await send(
            channel,
            content=f"Usage: `{SIGNAL_COMMAND} <ticker>` (e.g. `{SIGNAL_COMMAND} NVDA`).",
        )
        return
    sym = args[0].strip('"').upper()
    try:
        call = await asyncio.to_thread(compute_timing, sym)
    except ReviewTickerNotFound:
        await send(channel, embeds=[error_embed(sym)])
        return
    except Exception as exc:  # network / feed hiccup
        print(f"signal failed for {sym}: {exc!r}")
        await send(
            channel,
            embeds=[
                discord.Embed(
                    title=f"Signal unavailable for {sym}",
                    description="Couldn't fetch market data — try again in a moment.",
                    color=GREY,
                )
            ],
        )
        return
    await send(channel, embeds=[timing_embed(call)])


async def handle_tracker(channel, arg_str: str = "") -> None:
    args = arg_str.strip().split()
    state = tracker.load_state()

    if not args:
        await send(
            channel,
            content=(
                f"Usage: `{TRACKER_COMMAND} <ticker>` to track, "
                f"`{TRACKER_COMMAND} remove <ticker>` to stop, "
                f"`{TRACKER_COMMAND} list` to see everything tracked."
            ),
        )
        return

    sub = args[0].lower()

    if sub == "list":
        entries = state["tickers"]
        if not entries:
            await send(channel, content="Nothing is being tracked yet.")
            return
        lines = []
        for sym, e in sorted(entries.items()):
            ch = client.get_channel(e.get("channel_id"))
            where = f"#{ch.name}" if ch else "unknown channel"
            lines.append(f"**{sym}** — last call: {e.get('last_call', '?')} · alerts in {where}")
        lines.append(f"\nChecked every {TRACKER_INTERVAL_MIN} minutes.")
        await send(channel, content="\n".join(lines))
        return

    if sub == "remove":
        if len(args) < 2:
            await send(channel, content=f"Usage: `{TRACKER_COMMAND} remove <ticker>`")
            return
        sym = args[1].upper()
        if tracker.remove(state, sym):
            await send(channel, content=f"Stopped tracking **{sym}**.")
        else:
            await send(channel, content=f"**{sym}** wasn't being tracked.")
        return

    # Default: add a ticker.
    sym = args[0].strip('"').upper()
    if sym in state["tickers"]:
        e = state["tickers"][sym]
        await send(
            channel,
            content=f"**{sym}** is already tracked (last call: {e.get('last_call', '?')}).",
        )
        return
    if len(state["tickers"]) >= tracker.MAX_TRACKED:
        await send(
            channel,
            content=(
                f"Tracker is full ({tracker.MAX_TRACKED} tickers). "
                f"Remove one first with `{TRACKER_COMMAND} remove <ticker>`."
            ),
        )
        return
    try:
        call = await asyncio.to_thread(compute_timing, sym)
    except ReviewTickerNotFound:
        await send(channel, embeds=[error_embed(sym)])
        return
    except Exception as exc:
        print(f"tracker add failed for {sym}: {exc!r}")
        await send(
            channel,
            content=f"Couldn't fetch data for **{sym}** right now — try again in a moment.",
        )
        return
    tracker.add(state, sym, channel.id, call.call)
    await send(
        channel,
        content=(
            f"Tracking **{sym}** — current call: **{call.call}**. "
            f"I'll post here whenever the call changes (checked every "
            f"{TRACKER_INTERVAL_MIN} minutes)."
        ),
    )


@tasks.loop(minutes=TRACKER_INTERVAL_MIN)
async def tracker_loop() -> None:
    state = tracker.load_state()
    for sym, entry in list(state["tickers"].items()):
        try:
            call = await asyncio.to_thread(compute_timing, sym)
        except Exception as exc:  # transient feed hiccup — try again next cycle
            print(f"tracker check failed for {sym}: {exc!r}")
            continue
        previous = tracker.update_call(state, sym, call.call)
        if previous is None:
            continue
        channel = client.get_channel(entry.get("channel_id"))
        if channel is None:
            try:
                channel = await client.fetch_channel(entry.get("channel_id"))
            except discord.HTTPException:
                print(f"tracker: channel unavailable for {sym}")
                continue
        await send(
            channel,
            content=f"Signal change on **{sym}**: {previous} → **{call.call}**",
            embeds=[timing_embed(call)],
        )


@tracker_loop.before_loop
async def _tracker_wait_ready() -> None:
    await client.wait_until_ready()


def toxicity_embed(display_name: str, report: toxicity.ToxicityReport) -> discord.Embed:
    if report.score < 20:
        label, color = "Low", GREEN
    elif report.score < 40:
        label, color = "Mild", GREEN
    elif report.score < 60:
        label, color = "Moderate", WORLDCUP_GOLD
    elif report.score < 80:
        label, color = "High", RED
    else:
        label, color = "Severe", RED

    filled = round(report.score / 10)
    bar = "#" * filled + "-" * (10 - filled)
    embed = discord.Embed(
        title=f"Toxicity report — {display_name}",
        description=f"**{report.score} / 100** — {label}\n`[{bar}]`",
        color=color,
    )
    embed.add_field(name="Messages analyzed", value=str(report.analyzed), inline=True)
    embed.add_field(name="Most toxic message", value=f"{report.worst_score} / 100", inline=True)
    if report.worst_score >= 40:
        embed.add_field(name="Worst excerpt", value=f"> {report.worst_excerpt}", inline=False)
    embed.set_footer(
        text="Automated estimate via Google Perspective API · message text only, not stored"
    )
    return embed


async def handle_toxic(message: discord.Message, arg_str: str = "") -> None:
    channel = message.channel
    args = arg_str.strip().split()

    if not args:
        await send(
            channel,
            content=f"Usage: `{TOXIC_COMMAND} @user [messages]` (default {TOXIC_DEFAULT_COUNT}, max {TOXIC_MAX_COUNT}).",
        )
        return

    if not PERSPECTIVE_API_KEY:
        await send(
            channel,
            content=(
                "The toxicity checker needs a (free) Google Perspective API key.\n"
                "Get one at <https://developers.perspectiveapi.com/>, then set "
                "`PERSPECTIVE_API_KEY` in `.env` and restart the bot."
            ),
        )
        return

    # How many messages (last numeric arg, if any).
    count = TOXIC_DEFAULT_COUNT
    name_parts = []
    for a in args:
        if a.isdigit():
            count = max(1, min(TOXIC_MAX_COUNT, int(a)))
        else:
            name_parts.append(a)
    query_name = " ".join(name_parts).lstrip("@").casefold()

    # Resolve the target: prefer an explicit @mention, else match by name
    # while scanning history (avoids needing the privileged members intent).
    target = message.mentions[0] if message.mentions else None

    def is_target(author) -> bool:
        if author.bot:
            return False
        if target is not None:
            return author.id == target.id
        return query_name in (
            author.name.casefold(),
            getattr(author, "display_name", author.name).casefold(),
        )

    if target is None and not query_name:
        await send(channel, content=f"Tell me who: `{TOXIC_COMMAND} @user [messages]`.")
        return

    texts: list[str] = []
    resolved_name = target.display_name if target else None
    try:
        async for m in channel.history(limit=TOXIC_HISTORY_SCAN):
            if m.id == message.id or not m.content:
                continue
            if m.content.startswith("!"):
                continue  # skip bot commands; we're scoring chat
            if is_target(m.author):
                texts.append(m.content)
                resolved_name = resolved_name or m.author.display_name
                if len(texts) >= count:
                    break
    except discord.Forbidden:
        await send(
            channel,
            content=(
                "I need the **Read Message History** permission in this channel "
                "to analyze messages."
            ),
        )
        return

    if not texts:
        who = resolved_name or " ".join(name_parts) or "that user"
        await send(
            channel,
            content=f"No recent messages from **{who}** found in this channel.",
        )
        return

    await send(
        channel,
        content=(
            f"Analyzing {len(texts)} message(s) from **{resolved_name}** — "
            f"takes about {len(texts)} seconds."
        ),
    )
    try:
        report = await asyncio.to_thread(toxicity.analyze, texts, PERSPECTIVE_API_KEY)
    except toxicity.QuotaExceeded:
        await send(channel, content="Perspective API quota exceeded — try again in a minute.")
        return
    except Exception as exc:
        print(f"toxicity failed: {exc!r}")
        await send(
            channel,
            content="Couldn't score those messages right now — try again in a moment.",
        )
        return
    await send(channel, embeds=[toxicity_embed(resolved_name, report)])


async def handle_review(channel, arg_str: str = "") -> None:
    query = arg_str.strip().split()
    if not query:
        await send(
            channel,
            content=f"Usage: `{REVIEW_COMMAND} <ticker>` (e.g. `{REVIEW_COMMAND} NVDA`).",
        )
        return
    sym = query[0].upper()
    try:
        review = await asyncio.to_thread(compute_review, sym)
    except ReviewTickerNotFound:
        await send(channel, embeds=[error_embed(sym)])
        return
    except Exception as exc:  # network / feed hiccup
        print(f"review failed for {sym}: {exc!r}")
        await send(
            channel,
            embeds=[
                discord.Embed(
                    title=f"Review unavailable for {sym}",
                    description="Couldn't fetch market data — try again in a moment.",
                    color=GREY,
                )
            ],
        )
        return
    await send(channel, embeds=[review_embed(review)])


async def handle_strategy(channel, arg_str: str = "") -> None:
    sub = arg_str.strip().lower()
    state = strategy.load_state()

    if sub == "enable":
        state["enabled"] = True
        state["channel_id"] = channel.id
        strategy.save_state(state)
        when = next_signal_run().strftime("%A %b %d, %I:%M %p %Z")
        await send(
            channel,
            content=(
                "Weekly strategy signal **enabled** — I'll post the check in this "
                f"channel every Friday after the close. Next check: {when}."
            ),
        )
    elif sub == "disable":
        state["enabled"] = False
        strategy.save_state(state)
        await send(channel, content="Weekly strategy signal **disabled**.")
    elif sub == "status":
        lines = [
            f"Signal: {'**enabled**' if state.get('enabled') else '**disabled**'}",
            f"Position: {state.get('last_target') or '(none committed yet)'}",
            f"Last run: {state.get('last_run') or 'never'}",
        ]
        if state.get("enabled"):
            lines.append(
                "Next check: " + next_signal_run().strftime("%A %b %d, %I:%M %p %Z")
            )
        await send(channel, content="\n".join(lines))
    elif sub == "check":
        try:
            sig = await asyncio.to_thread(strategy.compute_signal, state)
        except Exception as exc:
            print(f"strategy check failed: {exc!r}")
            await send(
                channel,
                embeds=[
                    discord.Embed(
                        title="Strategy check failed",
                        description="Couldn't fetch market data — try again in a moment.",
                        color=GREY,
                    )
                ],
            )
            return
        await send(channel, embeds=[signal_embed(sig, dry_run=True)])
    else:
        await send(
            channel,
            content=f"Usage: `{STRATEGY_COMMAND} enable | disable | status | check`",
        )


@tasks.loop(time=SIGNAL_TIME)
async def weekly_signal() -> None:
    if datetime.datetime.now(MARKET_TZ).weekday() != SIGNAL_WEEKDAY:
        return
    state = strategy.load_state()
    if not state.get("enabled") or not state.get("channel_id"):
        return
    channel = client.get_channel(state["channel_id"])
    if channel is None:
        try:
            channel = await client.fetch_channel(state["channel_id"])
        except discord.HTTPException:
            print("weekly signal: channel unavailable")
            return
    try:
        sig = await asyncio.to_thread(strategy.compute_signal, state)
    except Exception as exc:
        print(f"weekly signal failed: {exc!r}")
        await send(
            channel,
            embeds=[
                discord.Embed(
                    title="Strategy signal failed",
                    description="Couldn't fetch market data. I'll retry next Friday; "
                    f"run `{STRATEGY_COMMAND} check` to preview manually.",
                    color=GREY,
                )
            ],
        )
        return
    strategy.commit(state, sig)
    await send(channel, content=sig.headline(), embeds=[signal_embed(sig, dry_run=False)])


# --------------------------------------------------------------------------
# 12-1 momentum rotation

_momentum_lock = asyncio.Lock()  # one universe scan at a time


def _fmt_day(iso: str) -> str:
    return datetime.date.fromisoformat(iso).strftime("%a %b %d, %Y")


def _rank_table(rows: list, extra_headers: tuple = ()) -> str:
    """rows: (rank, symbol, ret_12_1, *extra columns as strings)."""
    head = f"{'#':>2}  {'Symbol':<6} {'12-1':>7}"
    if extra_headers:
        head += "  " + "  ".join(extra_headers)
    lines = [head]
    for rank, sym, ret, *extra in rows:
        line = f"{rank:>2}  {sym:<6} {ret:>+7.0%}"
        if extra:
            line += "  " + "  ".join(extra)
        lines.append(line)
    return "```\n" + "\n".join(lines) + "\n```"


def momentum_holdings_embed(state: dict, prices: dict) -> discord.Embed:
    last = state.get("last_rebalance")
    today = datetime.datetime.now(MARKET_TZ).date()
    nxt = momentum.next_rebalance_date(today, last)
    holdings = state.get("holdings") or []
    spy = f"SPY {state.get('spy_close', 0):,.2f} vs 200-day {state.get('spy_sma200', 0):,.2f}"

    if state.get("in_cash") or not holdings:
        embed = discord.Embed(
            title="Momentum: 100% cash",
            description=(
                f"SPY closed below its 200-day average at the {_fmt_day(last)} "
                f"month end ({spy}), so the strategy sits in cash this month."
            ),
            color=GREY,
        )
        watch = state.get("watchlist") or []
        if watch:
            embed.add_field(
                name="Top of the ranking (would be bought if the filter clears)",
                value=_rank_table([(w["rank"], w["symbol"], w["ret_12_1"]) for w in watch]),
                inline=False,
            )
    else:
        rows, moves = [], []
        for h in holdings:
            now = prices.get(h["symbol"])
            if now:
                chg = now / h["ref_price"] - 1
                moves.append(chg)
                extra = [f"{now:>9,.2f}", f"{chg:>+6.1%}"]
            else:
                extra = [f"{'n/a':>9}", f"{'':>6}"]
            rows.append((h["rank"], h["symbol"], h["ret_12_1"], *extra))
        embed = discord.Embed(
            title=f"Momentum holdings — {len(holdings)} stocks, equal weight",
            description=f"Set at the {_fmt_day(last)} close · market filter on ({spy}).",
            color=GREEN,
        )
        embed.add_field(
            name="Holdings — 10% each (12-1 = ranking return)",
            value=_rank_table(rows, (f"{'Price':>9}", f"{'Since':>6}")),
            inline=False,
        )
        if moves:
            avg = sum(moves) / len(moves)
            embed.add_field(
                name="Portfolio since rebalance",
                value=f"{avg:+.2%} (equal weight, vs. rebalance-day close)",
                inline=False,
            )
    embed.add_field(
        name="Next rebalance",
        value=f"{nxt.strftime('%a %b %d')} close · orders for the "
        f"{momentum.next_trading_day(nxt).strftime('%a %b %d')} open",
        inline=False,
    )
    embed.set_footer(text="12-1 momentum rotation · signal, not financial advice")
    return embed


def momentum_rebalance_embed(reb: momentum.Rebalance, *, dry_run: bool) -> discord.Embed:
    day = _fmt_day(reb.as_of)
    spy = f"SPY {reb.spy_close:,.2f} vs 200-day {reb.spy_sma200:,.2f} ({reb.spy_distance_pct:+.1f}%)"
    if reb.risk_on:
        title = f"Momentum rebalance — {day}"
        desc = f"Market filter on: {spy}."
        color = GREEN
    else:
        title = f"Momentum: move to cash — {day}" if reb.sells else f"Momentum: stay in cash — {day}"
        desc = f"Market filter off: {spy}. Holding cash for the month."
        color = GREY
    embed = discord.Embed(
        title=("[preview] " if dry_run else "") + title, description=desc, color=color
    )
    if reb.sells:
        embed.add_field(
            name=f"Sell ({len(reb.sells)})",
            value="\n".join(f"{s} — {why}" for s, why in reb.sells),
            inline=False,
        )
    if reb.buys:
        embed.add_field(name=f"Buy ({len(reb.buys)})", value=" ".join(reb.buys), inline=False)
    if reb.holds:
        embed.add_field(name=f"Keep ({len(reb.holds)})", value=" ".join(reb.holds), inline=False)
    if reb.holdings:
        embed.add_field(
            name="Target portfolio — 10% each",
            value=_rank_table(
                [(c.rank, c.symbol, c.ret_12_1, f"{c.close:>9,.2f}") for c in reb.holdings],
                (f"{'Close':>9}",),
            ),
            inline=False,
        )
    elif reb.ranked:
        embed.add_field(
            name="Top of the ranking (not bought while in cash)",
            value=_rank_table([(c.rank, c.symbol, c.ret_12_1) for c in reb.ranked[:10]]),
            inline=False,
        )
    open_day = momentum.next_trading_day(datetime.date.fromisoformat(reb.as_of))
    footer = (
        f"Orders for the {open_day.strftime('%a %b %d')} open · "
        f"{reb.eligible} of {reb.scanned} stocks passed the filters · "
        "signal, not financial advice"
    )
    if dry_run:
        footer += " · dry run, holdings unchanged"
    embed.set_footer(text=footer)
    return embed


def _current_prices(symbols: list) -> dict:
    def one(sym):
        try:
            return sym, get_quote(sym).price
        except Exception:
            return sym, None

    with ThreadPoolExecutor(5) as ex:
        return dict(ex.map(one, symbols))


def _momentum_failed(what: str) -> discord.Embed:
    return discord.Embed(
        title=f"Momentum {what} failed",
        description="Couldn't fetch market data — try again in a few minutes.",
        color=GREY,
    )


async def handle_momentum(channel, arg_str: str = "") -> None:
    sub = arg_str.strip().lower()
    state = momentum.load_state()
    today = datetime.datetime.now(MARKET_TZ).date()

    if sub in ("", "holdings"):
        seed_day = momentum.previous_month_end(today)
        if (state.get("last_rebalance") or "") < seed_day.isoformat():
            # First run (or a missed month end): build holdings as of the most
            # recent month-end close.
            if _momentum_lock.locked():
                await send(channel, content="A momentum scan is already running — try again in a minute.")
                return
            await send(
                channel,
                content=f"Building holdings from the {seed_day.strftime('%b %d')} month-end "
                "close — scanning ~2,000 stocks, about a minute…",
            )
            async with _momentum_lock:
                try:
                    reb = await asyncio.to_thread(momentum.scan, state, seed_day)
                except Exception as exc:
                    print(f"momentum seed failed: {exc!r}")
                    await send(channel, embeds=[_momentum_failed("scan")])
                    return
                momentum.commit(state, reb)
        syms = [] if state.get("in_cash") else [h["symbol"] for h in state.get("holdings", [])]
        prices = await asyncio.to_thread(_current_prices, syms) if syms else {}
        await send(channel, embeds=[momentum_holdings_embed(state, prices)])

    elif sub == "enable":
        state["enabled"] = True
        state["channel_id"] = channel.id
        momentum.save_state(state)
        nxt = momentum.next_rebalance_date(today, state.get("last_rebalance"))
        await send(
            channel,
            content=(
                "Monthly momentum signal **enabled** — I'll post the rebalance in this "
                f"channel after the close on the last trading day of each month. "
                f"Next: {nxt.strftime('%A %b %d')}."
            ),
        )
    elif sub == "disable":
        state["enabled"] = False
        momentum.save_state(state)
        await send(
            channel,
            content="Monthly momentum posts **disabled** (holdings still update each month end).",
        )
    elif sub == "status":
        nxt = momentum.next_rebalance_date(today, state.get("last_rebalance"))
        held = state.get("holdings") or []
        position = (
            "cash (market filter)"
            if state.get("in_cash")
            else (" ".join(h["symbol"] for h in held) or "(none yet)")
        )
        lines = [
            f"Posts: {'**enabled**' if state.get('enabled') else '**disabled**'}",
            f"Position: {position}",
            f"Last rebalance: {state.get('last_rebalance') or 'never'}",
            f"Next rebalance: {nxt.strftime('%A %b %d')} after the close",
        ]
        await send(channel, content="\n".join(lines))
    elif sub in ("preview", "check"):
        if _momentum_lock.locked():
            await send(channel, content="A momentum scan is already running — try again in a minute.")
            return
        await send(
            channel,
            content="Running a dry-run rebalance on the latest close — scanning ~2,000 stocks, about a minute…",
        )
        async with _momentum_lock:
            try:
                reb = await asyncio.to_thread(momentum.scan, state)
            except Exception as exc:
                print(f"momentum preview failed: {exc!r}")
                await send(channel, embeds=[_momentum_failed("preview")])
                return
        await send(channel, embeds=[momentum_rebalance_embed(reb, dry_run=True)])
    else:
        await send(
            channel,
            content=f"Usage: `{MOMENTUM_COMMAND}` for holdings, or "
            f"`{MOMENTUM_COMMAND} enable | disable | status | preview`",
        )


@tasks.loop(time=MOMENTUM_TIMES)
async def monthly_momentum() -> None:
    now = datetime.datetime.now(MARKET_TZ)
    today = now.date()
    if today != momentum.last_trading_day_of_month(today.year, today.month):
        return
    state = momentum.load_state()
    if state.get("last_rebalance") == today.isoformat():
        return  # already done (earlier slot succeeded)
    final_try = now.hour >= MOMENTUM_TIMES[-1].hour
    async with _momentum_lock:
        try:
            reb = await asyncio.to_thread(momentum.scan, state, today, require_fresh=True)
        except Exception as exc:
            print(f"monthly momentum failed: {exc!r}")
            reb = None
        if reb is not None:
            state = momentum.load_state()  # pick up enable/disable during the scan
            momentum.commit(state, reb)
    if not state.get("enabled") or not state.get("channel_id"):
        return
    if reb is None and not final_try:
        return  # a later slot will retry
    channel = client.get_channel(state["channel_id"])
    if channel is None:
        try:
            channel = await client.fetch_channel(state["channel_id"])
        except discord.HTTPException:
            print("monthly momentum: channel unavailable")
            return
    if reb is None:
        await send(
            channel,
            embeds=[
                discord.Embed(
                    title="Momentum rebalance failed",
                    description="Couldn't fetch month-end market data. Run "
                    f"`{MOMENTUM_COMMAND}` tomorrow to rebuild holdings from today's close.",
                    color=GREY,
                )
            ],
        )
        return
    await send(channel, content=reb.headline(), embeds=[momentum_rebalance_embed(reb, dry_run=False)])


async def send(
    channel: discord.abc.Messageable,
    *,
    embeds: list[discord.Embed] | None = None,
    content: str | None = None,
) -> None:
    # Reply in the channel the command came from (up to 10 embeds per message).
    try:
        await channel.send(content=content or None, embeds=embeds or [])
    except discord.Forbidden:
        name = getattr(channel, "name", getattr(channel, "id", "?"))
        print(f"Forbidden sending in #{name}")
        # Most likely missing 'Embed Links'; try a plain-text heads-up so the
        # failure isn't silent (needs only 'Send Messages').
        try:
            await channel.send(
                "I can't post here — please grant me **Send Messages** and "
                "**Embed Links** permission in this channel."
            )
        except discord.Forbidden:
            pass


@client.event
async def on_ready() -> None:
    print(
        f"Logged in as {client.user} — listening for "
        f"'{COMMAND_PREFIX} <TICKER>', '{TRENDERS_COMMAND}', '{FACT_COMMAND}', "
        f"'{SOCCER_COMMAND}', '{WORLDCUP_COMMAND}', '{STATS_COMMAND}', "
        f"'{STRATEGY_COMMAND}', '{REVIEW_COMMAND}', '{SIGNAL_COMMAND}', "
        f"'{TRACKER_COMMAND}', '{TOXIC_COMMAND}', '{MOMENTUM_COMMAND}'"
    )
    if not weekly_signal.is_running():
        weekly_signal.start()
    if not tracker_loop.is_running():
        tracker_loop.start()
    if not monthly_momentum.is_running():
        monthly_momentum.start()


async def handle_price(channel, arg_str: str) -> None:
    args = arg_str.split()
    if not args:
        await send(channel, content=f"Usage: `{COMMAND_PREFIX} NVDA` (up to {MAX_TICKERS} tickers).")
        return

    embeds: list[discord.Embed] = []
    for sym in args[:MAX_TICKERS]:
        try:
            embeds.append(build_embed(get_quote(sym)))
        except TickerNotFound:
            embeds.append(error_embed(sym.upper()))
        except Exception as exc:  # network / Yahoo hiccup
            print(f"lookup failed for {sym}: {exc!r}")
            embeds.append(
                discord.Embed(
                    title=f"Error fetching {sym.upper()}",
                    description="The market data service is unavailable right now.",
                    color=GREY,
                )
            )
    await send(channel, embeds=embeds)


async def handle_trenders(channel) -> None:
    try:
        embed = await asyncio.to_thread(movers_embed)
    except MoversUnavailable as exc:
        print(f"movers failed: {exc!r}")
        await send(
            channel,
            embeds=[
                discord.Embed(
                    title="Movers unavailable",
                    description="Couldn't fetch market movers right now — try again in a moment.",
                    color=GREY,
                )
            ],
        )
        return
    await send(channel, embeds=[embed])


async def handle_fact(channel) -> None:
    try:
        await send(channel, embeds=[fact_embed()])
    except NoFactAvailable as exc:
        print(f"fact lookup failed: {exc!r}")
        await send(
            channel,
            embeds=[
                discord.Embed(
                    title="No fact available",
                    description="Couldn't reach the fact service — try again in a moment.",
                    color=GREY,
                )
            ],
        )


async def handle_fixtures(channel, cfg: dict, arg_str: str = "") -> None:
    team = arg_str.strip() or None
    try:
        await send(channel, embeds=[fixtures_embed(cfg, team)])
    except NoMatchesAvailable as exc:
        print(f"{cfg['league']} lookup failed: {exc!r}")
        await send(
            channel,
            embeds=[
                discord.Embed(
                    title="Fixtures unavailable",
                    description="Couldn't reach the fixtures feed — try again in a moment.",
                    color=GREY,
                )
            ],
        )


async def handle_stats(channel, arg_str: str = "") -> None:
    query = arg_str.strip()
    if not query:
        await send(
            channel,
            content=f"Usage: `{STATS_COMMAND} <team>` — preview that team's next match "
            f"(e.g. `{STATS_COMMAND} seattle`).",
        )
        return
    try:
        # ~8 blocking HTTP calls — run off the event loop.
        preview = await asyncio.to_thread(get_stats_preview, query)
    except StatsUnavailable as exc:
        await send(
            channel,
            embeds=[
                discord.Embed(
                    title="No preview available",
                    description=str(exc),
                    color=GREY,
                )
            ],
        )
        return
    except Exception as exc:  # network / feed hiccup
        print(f"stats failed for {query!r}: {exc!r}")
        await send(
            channel,
            embeds=[
                discord.Embed(
                    title="Stats unavailable",
                    description="Couldn't build the preview right now — try again in a moment.",
                    color=GREY,
                )
            ],
        )
        return
    await send(channel, embeds=[stats_embed(preview)])


def matches(content_lower: str, command: str) -> bool:
    # Match the command as a whole word: exact, or followed by a space.
    return content_lower == command or content_lower.startswith(command + " ")


@client.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return

    content = message.content.strip()
    lower = content.lower()
    channel = message.channel

    if matches(lower, HELP_COMMAND.lower()):
        await send(channel, embeds=[help_embed()])
    elif matches(lower, TRENDERS_COMMAND.lower()):
        await handle_trenders(channel)
    elif matches(lower, FACT_COMMAND.lower()):
        await handle_fact(channel)
    elif matches(lower, STRATEGY_COMMAND.lower()):
        await handle_strategy(channel, content[len(STRATEGY_COMMAND):])
    elif matches(lower, REVIEW_COMMAND.lower()):
        await handle_review(channel, content[len(REVIEW_COMMAND):])
    elif matches(lower, SIGNAL_COMMAND.lower()):
        await handle_signal(channel, content[len(SIGNAL_COMMAND):])
    elif matches(lower, TRACKER_COMMAND.lower()):
        await handle_tracker(channel, content[len(TRACKER_COMMAND):])
    elif matches(lower, MOMENTUM_COMMAND.lower()):
        await handle_momentum(channel, content[len(MOMENTUM_COMMAND):])
    elif matches(lower, TOXIC_COMMAND.lower()):
        await handle_toxic(message, content[len(TOXIC_COMMAND):])
    elif matches(lower, STATS_COMMAND.lower()):
        await handle_stats(channel, content[len(STATS_COMMAND):])
    elif matches(lower, WORLDCUP_COMMAND.lower()):
        await handle_fixtures(channel, COMPETITIONS["worldcup"], content[len(WORLDCUP_COMMAND):])
    elif matches(lower, SOCCER_COMMAND.lower()):
        await handle_fixtures(channel, COMPETITIONS["mls"], content[len(SOCCER_COMMAND):])
    elif matches(lower, COMMAND_PREFIX.lower()):
        await handle_price(channel, content[len(COMMAND_PREFIX):])


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            "Missing required env var: DISCORD_BOT_TOKEN"
            "\nCopy .env.example to .env and fill it in."
        )
    client.run(BOT_TOKEN)


if __name__ == "__main__":
    main()
