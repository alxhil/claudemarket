"""12-1 Momentum Rotation — monthly stock-selection signal.

Rules:

- Universe: US-listed common stocks priced at least $10, trading at least
  $50M/day (20-day average dollar volume), and closing above their own
  200-day average. Funds and ETFs are excluded.
- Rank by the return from 12 months ago up to 1 month ago (t-252 to t-21
  trading days), skipping the most recent month.
- Hold the top 10, equal weight (10% each).
- Rebalance on the last trading day of each month; orders are meant for
  the next morning's opening auction.
- Low turnover: a stock already held is kept as long as it stays in the
  top 20. Open slots are filled from the top of the ranking.
- Market filter: if SPY closes below its 200-day average at month end,
  sell everything and hold cash for the month.
- No stop-losses or profit targets; a stock leaves only when it drops out
  of the ranking.

This module only produces a SIGNAL for Discord. It does not (and must
not) place trades.

State persists in momentum_state.json; only commit() writes holdings —
scan() is always read-only.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

TOP_N = 10
KEEP_RANK = 20
MIN_PRICE = 10.0
MIN_DOLLAR_VOLUME = 50e6
ADV_DAYS = 20
SMA_DAYS = 200
LOOKBACK = 252  # ~12 months of trading days
SKIP = 21  # ~1 month of trading days
MARKET_SYMBOL = "SPY"

MARKET_TZ = ZoneInfo("America/New_York")
STATE_PATH = Path(__file__).resolve().parent / "momentum_state.json"

_UA = {"User-Agent": "Mozilla/5.0"}
_YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
_NASDAQ_SCREENER = "https://api.nasdaq.com/api/screener/stocks"
_WORKERS = 8
# Funds, ETFs/ETNs and similar vehicles that slip into the stock screener.
_FUND_RE = re.compile(r"\b(ETF|ETN|Fund|Index|Closed[- ]End)\b", re.I)
# Strip share-class / security-type suffixes to spot duplicate listings of
# one company (GOOG / GOOGL) so it can't take two slots.
_CLASS_RE = re.compile(
    r"\s+(Class [A-Z]\b|Series [A-Z]\b|Common Stock|Capital Stock|Ordinary Shares"
    r"|American Depositary|Common Shares|Subordinate Voting).*$",
    re.I,
)


class MomentumError(Exception):
    pass


# --------------------------------------------------------------------------
# NYSE calendar


def _easter(year: int) -> dt.date:
    # Anonymous Gregorian algorithm.
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    return first + dt.timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> dt.date:
    nxt = dt.date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - dt.timedelta(days=1)
    return last - dt.timedelta(days=(last.weekday() - weekday) % 7)


def _observed(d: dt.date) -> Optional[dt.date]:
    if d.weekday() == 5:  # Saturday -> Friday
        # NYSE doesn't close on Dec 31 for a Saturday New Year's Day.
        return None if (d.month, d.day) == (1, 1) else d - dt.timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + dt.timedelta(days=1)
    return d


def nyse_holidays(year: int) -> set:
    days = {
        _observed(dt.date(year, 1, 1)),
        _nth_weekday(year, 1, 0, 3),  # MLK Day
        _nth_weekday(year, 2, 0, 3),  # Presidents Day
        _easter(year) - dt.timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed(dt.date(year, 6, 19)),  # Juneteenth
        _observed(dt.date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed(dt.date(year, 12, 25)),
    }
    days.discard(None)
    return days


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def last_trading_day_of_month(year: int, month: int) -> dt.date:
    d = dt.date(year + (month == 12), month % 12 + 1, 1) - dt.timedelta(days=1)
    while not is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d


def next_trading_day(d: dt.date) -> dt.date:
    d += dt.timedelta(days=1)
    while not is_trading_day(d):
        d += dt.timedelta(days=1)
    return d


def previous_month_end(today: dt.date) -> dt.date:
    """Most recent month-end rebalance date strictly before this month."""
    first = today.replace(day=1) - dt.timedelta(days=1)
    return last_trading_day_of_month(first.year, first.month)


def next_rebalance_date(today: dt.date, last_rebalance: Optional[str]) -> dt.date:
    d = last_trading_day_of_month(today.year, today.month)
    if d < today or (last_rebalance and last_rebalance >= d.isoformat()):
        nm = d.replace(day=1) + dt.timedelta(days=32)
        d = last_trading_day_of_month(nm.year, nm.month)
    return d


# --------------------------------------------------------------------------
# Data


def get_universe(timeout: float = 30.0) -> List[dict]:
    """US-listed common stocks from NASDAQ's screener (ETFs aren't in it).

    Loosely pre-filtered on today's snapshot; the real price / volume /
    trend filters are applied on the as-of date from daily history.
    """
    resp = requests.get(
        _NASDAQ_SCREENER,
        params={"tableonly": "true", "download": "true"},
        headers={**_UA, "Accept": "application/json"},
        timeout=timeout,
    )
    resp.raise_for_status()
    rows = ((resp.json().get("data") or {}).get("rows")) or []
    if not rows:
        raise MomentumError("stock universe unavailable")

    def num(x) -> float:
        try:
            return float(str(x).replace("$", "").replace(",", ""))
        except ValueError:
            return 0.0

    out = []
    for r in rows:
        sym = (r.get("symbol") or "").strip()
        name = (r.get("name") or "").strip()
        if not sym or any(ch in sym for ch in "^/. ") or _FUND_RE.search(name):
            continue
        price = num(r.get("lastsale"))
        dollar_vol = price * num(r.get("volume"))
        if price >= 5 and (dollar_vol >= 20e6 or num(r.get("marketCap")) >= 3e9):
            out.append({"symbol": sym, "name": name})
    return out


_local = threading.local()


def _session() -> requests.Session:
    s = getattr(_local, "session", None)
    if s is None:
        s = _local.session = requests.Session()
        s.headers.update(_UA)
    return s


def get_history(
    symbol: str, start: dt.date, end: dt.date, timeout: float = 15.0
) -> Tuple[List[dt.date], List[float], List[float], List[float]]:
    """Daily (dates, closes, adjusted closes, volumes) for start..end."""
    p1 = int(dt.datetime.combine(start, dt.time(), MARKET_TZ).timestamp())
    p2 = int(
        dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), MARKET_TZ).timestamp()
    )
    params = {"period1": p1, "period2": p2, "interval": "1d"}
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        for host in _YAHOO_HOSTS:
            try:
                resp = _session().get(
                    f"https://{host}/v8/finance/chart/{symbol}",
                    params=params,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                last_exc = exc
                continue
            if resp.status_code in (429, 500, 502, 503):
                last_exc = requests.HTTPError(f"{resp.status_code} from {host}")
                continue
            if resp.status_code == 404:
                raise MomentumError(f"no data for {symbol}")
            resp.raise_for_status()
            result = (resp.json().get("chart", {}).get("result") or [None])[0]
            if not result:
                raise MomentumError(f"no data for {symbol}")
            ts = result.get("timestamp") or []
            ind = result.get("indicators", {})
            q = (ind.get("quote") or [{}])[0]
            closes = q.get("close") or []
            vols = q.get("volume") or []
            adj = ((ind.get("adjclose") or [{}])[0]).get("adjclose") or closes
            dates, c_out, a_out, v_out = [], [], [], []
            for i, t in enumerate(ts):
                c = closes[i] if i < len(closes) else None
                if c is None:
                    continue
                a = adj[i] if i < len(adj) and adj[i] is not None else c
                v = vols[i] if i < len(vols) and vols[i] is not None else 0
                dates.append(dt.datetime.fromtimestamp(t, MARKET_TZ).date())
                c_out.append(float(c))
                a_out.append(float(a))
                v_out.append(float(v))
            return dates, c_out, a_out, v_out
        time.sleep(1.0 * (attempt + 1))
    raise MomentumError(f"market data unavailable for {symbol}") from last_exc


# --------------------------------------------------------------------------
# Scan


@dataclass
class Candidate:
    symbol: str
    name: str
    close: float
    sma200: float
    dollar_volume: float
    ret_12_1: float
    rank: int = 0


@dataclass
class Rebalance:
    as_of: str
    spy_close: float
    spy_sma200: float
    holdings: List[Candidate]  # target portfolio after this rebalance
    ranked: List[Candidate]  # top of the ranking, for display
    buys: List[str]
    sells: List[Tuple[str, str]]  # (symbol, reason)
    holds: List[str]
    scanned: int
    eligible: int
    failed: int
    was_cash: bool

    @property
    def risk_on(self) -> bool:
        return self.spy_close >= self.spy_sma200

    @property
    def spy_distance_pct(self) -> float:
        return (self.spy_close / self.spy_sma200 - 1) * 100

    def headline(self) -> str:
        if not self.risk_on:
            if self.sells:
                return "SIGNAL: SELL ALL " + " ".join(s for s, _ in self.sells) + " · HOLD CASH"
            return "SIGNAL: HOLD CASH"
        if not self.buys and not self.sells:
            return "SIGNAL: HOLD " + " ".join(h.symbol for h in self.holdings)
        parts = []
        if self.sells:
            parts.append("SELL " + " ".join(s for s, _ in self.sells))
        if self.buys:
            parts.append("BUY " + " ".join(self.buys))
        return "SIGNAL: " + " · ".join(parts)


def _evaluate(meta: dict, as_of: dt.date, start: dt.date) -> Optional[Candidate]:
    dates, closes, adj, vols = get_history(meta["symbol"], start, as_of)
    # Truncate to the as-of date (history requests can include later bars).
    n = len(dates)
    while n and dates[n - 1] > as_of:
        n -= 1
    if n < LOOKBACK + 1 or (as_of - dates[n - 1]).days > 5:
        return None  # too little history, or stale / halted
    closes, adj, vols = closes[:n], adj[:n], vols[:n]
    close = closes[-1]
    sma = sum(closes[-SMA_DAYS:]) / SMA_DAYS
    adv = sum(c * v for c, v in zip(closes[-ADV_DAYS:], vols[-ADV_DAYS:])) / ADV_DAYS
    if close < MIN_PRICE or adv < MIN_DOLLAR_VOLUME or close <= sma:
        return None
    past, recent = adj[-1 - LOOKBACK], adj[-1 - SKIP]
    if past <= 0:
        return None
    return Candidate(
        symbol=meta["symbol"],
        name=meta["name"],
        close=close,
        sma200=sma,
        dollar_volume=adv,
        ret_12_1=recent / past - 1,
    )


def _company_key(name: str) -> str:
    return _CLASS_RE.sub("", name).strip().lower() or name.lower()


def scan(state: dict, as_of: Optional[dt.date] = None, *, require_fresh: bool = False) -> Rebalance:
    """Rank the universe as of a date and build the target portfolio.

    Read-only: never writes state. With require_fresh, SPY's latest bar must
    be the as-of date (guards a month-end run against stale data).
    """
    today = dt.datetime.now(MARKET_TZ).date()
    as_of = as_of or today
    start = as_of - dt.timedelta(days=420)  # ~290 trading days

    s_dates, s_closes, _, _ = get_history(MARKET_SYMBOL, start, as_of)
    n = len(s_dates)
    while n and s_dates[n - 1] > as_of:
        n -= 1
    if n < SMA_DAYS:
        raise MomentumError("not enough SPY history")
    if require_fresh and s_dates[n - 1] != as_of:
        raise MomentumError(f"SPY data not updated for {as_of} yet")
    effective = s_dates[n - 1]
    spy_close = s_closes[n - 1]
    spy_sma = sum(s_closes[n - SMA_DAYS:n]) / SMA_DAYS

    universe = get_universe()
    failed = 0

    def work(meta):
        try:
            return _evaluate(meta, effective, start)
        except Exception:
            return "failed"

    with ThreadPoolExecutor(_WORKERS) as ex:
        results = list(ex.map(work, universe))
    eligible = []
    for r in results:
        if r == "failed":
            failed += 1
        elif r is not None:
            eligible.append(r)
    if failed > 0.2 * max(len(universe), 1):
        raise MomentumError(f"too many data failures ({failed}/{len(universe)})")

    eligible.sort(key=lambda c: -c.ret_12_1)
    ranked: List[Candidate] = []
    seen = set()
    for c in eligible:
        key = _company_key(c.name)
        if key in seen:
            continue  # second share class of a company already ranked
        seen.add(key)
        c.rank = len(ranked) + 1
        ranked.append(c)
    by_symbol = {c.symbol: c for c in ranked}

    prev = [h["symbol"] for h in state.get("holdings", [])]
    was_cash = bool(state.get("in_cash")) or not prev

    if spy_close < spy_sma:
        target: List[Candidate] = []
    else:
        keep = [by_symbol[s] for s in prev if s in by_symbol and by_symbol[s].rank <= KEEP_RANK]
        keep.sort(key=lambda c: c.rank)
        target = keep[:TOP_N]
        for c in ranked:
            if len(target) >= TOP_N:
                break
            if c not in target:
                target.append(c)
        target.sort(key=lambda c: c.rank)

    target_syms = {c.symbol for c in target}
    sells = []
    for s in prev:
        if s in target_syms:
            continue
        if spy_close < spy_sma:
            reason = "market filter (SPY below 200-day)"
        elif s in by_symbol:
            reason = f"fell to rank {by_symbol[s].rank}"
        else:
            reason = "no longer passes the filters"
        sells.append((s, reason))
    buys = [c.symbol for c in target if c.symbol not in prev]
    holds = [c.symbol for c in target if c.symbol in prev]

    return Rebalance(
        as_of=effective.isoformat(),
        spy_close=spy_close,
        spy_sma200=spy_sma,
        holdings=target,
        ranked=ranked[:KEEP_RANK],
        buys=buys,
        sells=sells,
        holds=holds,
        scanned=len(universe),
        eligible=len(ranked),
        failed=failed,
        was_cash=was_cash,
    )


# --------------------------------------------------------------------------
# State


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n")


def commit(state: dict, reb: Rebalance) -> None:
    prev = {h["symbol"]: h for h in state.get("holdings", [])}
    holdings = []
    for c in reb.holdings:
        old = prev.get(c.symbol)
        holdings.append(
            {
                "symbol": c.symbol,
                "name": c.name,
                "rank": c.rank,
                "ret_12_1": round(c.ret_12_1, 4),
                # Price at this rebalance's close — the reference for
                # "since rebalance" performance.
                "ref_price": round(c.close, 4),
                # When the position was first opened (kept across holds).
                "since": old["since"] if old else reb.as_of,
            }
        )
    state["holdings"] = holdings
    state["in_cash"] = not reb.risk_on
    # Top of the ranking regardless of the market filter — shown while in cash.
    state["watchlist"] = [
        {"symbol": c.symbol, "rank": c.rank, "ret_12_1": round(c.ret_12_1, 4)}
        for c in reb.ranked[:TOP_N]
    ]
    state["last_rebalance"] = reb.as_of
    state["spy_close"] = round(reb.spy_close, 2)
    state["spy_sma200"] = round(reb.spy_sma200, 2)
    state["last_run"] = dt.datetime.now(MARKET_TZ).isoformat(timespec="minutes")
    save_state(state)
