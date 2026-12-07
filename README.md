# Discord Market-Price Bot

Type `!price NVDA` in a Discord channel and the bot replies **in that same
channel** with the current price and today's gain/loss. Quotes come from
Yahoo Finance's public endpoint (no API key, covers NASDAQ, NYSE, AMEX,
and more).

The bot reads commands and posts replies over the gateway using its bot
token, so it needs **View Channel**, **Send Messages**, and **Embed Links**
permission in the channels where it's used.

```
!price NVDA
!price AAPL MSFT TSLA      # up to 5 tickers at once
!trenders                 # today's top 5 gainers and losers
!randomfact               # a random trivia fact
!soccer                   # next 3 upcoming US (MLS) matches
!soccer seattle           # filter to one club (name or abbreviation)
!soccer LA Galaxy         # multi-word names work too
!worldcup                 # next 3 upcoming FIFA World Cup matches
!worldcup usa             # filter to one country
!stats seattle            # preview a team's next match (passing, corners, H2H)
!strategy check           # weekly QQQ trend signal (enable/disable/status/check)
!review NVDA              # technical review with a Buy/Hold/Sell read
!signal NVDA              # timing call: buy now / buy the dip / take profits / sell
!tracker NVDA             # alert this channel when NVDA's signal changes
!tracker remove NVDA      # stop tracking
!tracker list             # everything being tracked
!momentum                 # 12-1 momentum strategy: current holdings
!momentum enable          # post the monthly rebalance in this channel
!toxic @user 20           # toxicity score (1-100) of a user's recent chat
!help                     # list all commands
```

## Commands

| Command | What it does | Data source |
|---------|--------------|-------------|
| `!price <TICKER>` | Live price + today's gain/loss (up to 5 tickers) | Yahoo Finance |
| `!trenders` | Today's top 5 stock gainers and top 5 losers | Yahoo Finance |
| `!randomfact` | A random trivia fact | uselessfacts, falls back to catfact.ninja |
| `!soccer` | Next 3 upcoming MLS fixtures (kickoff in ET, venue, moneyline odds) | ESPN + The Odds API |
| `!soccer <team>` | Up to 5 upcoming fixtures for one club (matches name or abbreviation) | ESPN + The Odds API |
| `!worldcup` | Next 3 upcoming FIFA World Cup matches (kickoff in ET, venue, moneyline odds) | ESPN + The Odds API |
| `!worldcup <country>` | Up to 5 upcoming fixtures for one country | ESPN + The Odds API |
| `!stats <team>` | Preview a team's next match: passing %, possession, corners/game (recent-form averages), and the last H2H result | ESPN |
| `!strategy <sub>` | Weekly QQQ trend-following signal (`enable`, `disable`, `status`, `check`) | Yahoo Finance |
| `!review <ticker>` | Technical review — trend (50/200-day SMA, golden/death cross), momentum (1-mo, MACD), RSI, 52-week range, volume — rolled into a Buy/Hold/Sell verdict | Yahoo Finance |
| `!signal <ticker>` | Timing call — combines trend regime with short-term state into buy now / buy the dip / take profits / sell now / wait, plus dip-buy, profit, and trend levels | Yahoo Finance |
| `!tracker <ticker>` | Watch a ticker: a background loop re-checks its `!signal` call every 10 minutes and posts an alert in the channel where it was added whenever the call changes. `remove <ticker>` stops, `list` shows all | Yahoo Finance |
| `!momentum [sub]` | 12-1 momentum rotation: current holdings with performance since the last rebalance. `enable` / `disable` the month-end post in this channel, `status`, `preview` (dry-run rebalance on the latest close) | NASDAQ screener + Yahoo Finance |
| `!toxic @user [n]` | Scores the user's last n messages in the channel (default 20, max 25) for toxicity, 1-100, with the worst message flagged | Google Perspective API |
| `!help` | List all commands | — |

### `!momentum` details

A monthly 12-1 momentum rotation. The bot only posts signals and never places
trades.

- **Universe:** US-listed common stocks (NASDAQ's stock screener, so no ETFs;
  names containing Fund / ETF / ETN are dropped too) priced at least $10, with
  20-day average dollar volume of at least $50M, closing above their own
  200-day average.
- **Rank:** return from 12 months ago to 1 month ago (t-252 to t-21 trading
  days, dividend-adjusted). A second share class of the same company (GOOG and
  GOOGL) is skipped.
- **Hold:** top 10, 10% each. A stock already held stays while it ranks in the
  top 20; open slots fill from the top of the ranking.
- **Market filter:** if SPY closes below its 200-day average at month end,
  everything goes to cash for the month.
- **Schedule:** the last NYSE trading day of each month (holidays included),
  scanned at 4:20pm ET with retries at 5:30 and 7:30pm. Orders are for the
  next morning's open. Holdings update every month end; the post goes to the
  channel where `!momentum enable` was run.
- A scan covers about 2,000 stocks and takes roughly a minute. If the bot
  missed a month end, `!momentum` rebuilds holdings from the latest month-end
  close. State lives in `momentum_state.json` (git-ignored).

### `!toxic` details

Requires a free [Perspective API](https://developers.perspectiveapi.com/) key
(`PERSPECTIVE_API_KEY` in `.env`) and the **Read Message History** channel
permission. Only raw message text is sent to the API — no usernames, ids, or
server info — with `doNotStore=true`. The free tier scores ~1 message/second,
so a 20-message report takes ~20s. Bot commands (lines starting with `!`) are
skipped; the target can be an `@mention` or an exact username.

### `!tracker` behavior

Alerts fire only on a **change** of call (e.g. BUY THE DIP → TAKE PROFITS,
HOLD → SELL NOW) — a stable signal stays quiet. Each ticker alerts in the
channel where it was added. Up to 12 tickers; tracked state persists in
`tracker_state.json` (git-ignored) so it survives restarts. The check
interval is configurable via `TRACKER_INTERVAL_MIN`.

### `!signal` logic

Regime (200-day SMA + 50/200 cross) crossed with short-term state (RSI-14 +
distance from the 50-day SMA):

| | Dip | Neutral | Extended |
|---|---|---|---|
| **Uptrend** | Buy now | Buy the dip | Take profits |
| **Downtrend** | Wait (falling knife) | Sell / avoid | Sell now |
| **Mixed** | Hold / wait | Hold / wait | Take profits |

Each call comes with levels: the dip-buy zone (recent support to the 50-day
SMA), the profit zone (20-day high), and the trend line (200-day SMA).
Automated indicator logic — not financial advice.

### `!review` scoring

Each indicator votes bullish (+1), bearish (−1), or neutral (0); the verdict
is the average vote: ≥ +0.25 → Buy, ≤ −0.25 → Sell, otherwise Hold. It's an
automated indicator summary computed from daily OHLCV data — not financial
advice, and marginal names can flip verdicts when they sit near a threshold.

### The `!strategy` signal

Rules, evaluated once a week at Friday's close (posted ~4:15pm ET):

- Hold **QQQ** while it closes at least **1% above** its 200-day moving average.
- If QQQ closes more than **1% below** the 200-day MA, move to the defensive
  asset with the best **3/6/12-month blended momentum** — GLD, IEF, or SHY —
  or **BIL** as the cash fallback when none has positive momentum.
- Inside the ±1% band, hold the current position (hysteresis, to avoid
  whipsaw churn when price hugs the average).

`!strategy enable` starts the weekly post **in the channel where you run it**
(that's also where the Friday signal appears). `!strategy check` is a dry run:
it posts a `[preview]` embed and never touches the committed position state,
which lives in `strategy_state.json` (git-ignored). Only the scheduled Friday
run commits state. If Friday is a market holiday the signal uses the most
recent close.

This is a signal only — the bot never places trades, and none of this is
financial advice.

### `!stats` details

Finds the team's next fixture (searches World Cup, then MLS), then averages
each side's passing %, possession, and corners over their last 3 games with
recorded stats (ESPN doesn't track season corner totals, so recent per-match
boxscores are averaged instead). Also shows the outcome of the two teams' most
recent prior meeting. Runs several ESPN calls, so it's a touch slower than the
other commands.

### Live odds for `!soccer`

Odds are optional. Set `ODDS_API_KEY` in `.env` with a free key from
[the-odds-api.com](https://the-odds-api.com/) (500 requests/month) and the
`!soccer` embed shows 3-way moneyline (home / draw / away) per match. Without
a key, fixtures still show — the odds line reads "not yet posted." Note that
books post MLS lines roughly 1–2 weeks before kickoff, so matches further out
may have no odds even with a key.

## How it replies

The bot holds a gateway connection (via the **bot token**) to *read*
commands, and posts each reply back into the **same channel** the command
came from. No webhook needed — that's why it needs channel permissions
(View Channel, Send Messages, Embed Links) rather than a webhook URL.

## Setup

1. **Install deps**
   ```bash
   pip install -r requirements.txt
   ```

2. **Create the bot** at <https://discord.com/developers/applications>
   - *New Application* → *Bot* → *Reset Token* → copy the token.
   - Under *Bot*, enable **MESSAGE CONTENT INTENT** (required to read commands).
   - Under *OAuth2 → URL Generator*: scope `bot`, permissions
     *View Channel* + *Send Messages* + *Embed Links*. Open the URL to invite it.

3. **Configure**
   ```bash
   cp .env.example .env
   # edit .env: paste DISCORD_BOT_TOKEN (and optional ODDS_API_KEY)
   ```

4. **Run**
   ```bash
   python bot.py
   ```

## Quick test of the data layer (no Discord needed)

```bash
python market.py NVDA
# NVDA (NasdaqGS): 123.45 USD  +2.10 (+1.73%)
```

## Files

- `bot.py` — gateway listener; replies in the originating channel.
- `market.py` — Yahoo Finance quote lookup (importable / runnable standalone).
- `momentum.py` — 12-1 momentum scan, NYSE calendar, and holdings state.
- `.env.example` — config template.

## Notes

- Prices are real-time-ish (delayed per Yahoo's terms); change % is vs the
  previous regular-session close.
- Works for ETFs, indices (`^GSPC`), FX (`EURUSD=X`), and crypto (`BTC-USD`)
  too, since those are all valid Yahoo symbols.
- Yahoo's endpoint is unofficial; for guaranteed SLAs use a keyed provider
  (Finnhub, Alpha Vantage, Twelve Data) — swap the implementation in
  `market.get_quote`.
