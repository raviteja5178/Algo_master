"""
Historical candle bootstrap.

Fetches enough SENSEX 1-minute candles from Zerodha's historical API
to warm up EMA9 and EMA21 before the live session begins.
At least 21 completed candles for each timeframe are required.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from broker.kite_client import get_kite
from market.candle_builder import Candle
from utils.logging_config import log_event
from utils.time_utils import IST, today_ist

logger = logging.getLogger(__name__)

# Standard Zerodha Instrument Tokens for Underlyings
INDEX_TOKENS: dict[str, int] = {
    "SENSEX": 265,
    "NIFTY": 256265,
    "FINNIFTY": 257801,
    "BANKNIFTY": 260105,
    "BANKEX": 274441,
    "MIDCPNIFTY": 288009,
}

# Kite Quote Exchange Symbols
INDEX_EXCHANGE_SYMBOLS: dict[str, str] = {
    "SENSEX": "BSE:SENSEX",
    "NIFTY": "NSE:NIFTY 50",
    "FINNIFTY": "NSE:NIFTY FIN SERVICE",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "BANKEX": "BSE:BANKEX",
    "MIDCPNIFTY": "NSE:NIFTY MID SELECT",
}

# BSE SENSEX spot — instrument_token for historical API (backward compatibility)
SENSEX_TOKEN = 265


def get_spot_token(underlying: str | None = None) -> int:
    """Return Kite instrument token for the specified or configured underlying."""
    from config import settings
    norm = settings.normalize_index_name(underlying or settings.UNDERLYING)
    return INDEX_TOKENS.get(norm, SENSEX_TOKEN)


def get_exchange_symbol(underlying: str | None = None) -> str:
    """Return Kite quote symbol (e.g. 'NSE:NIFTY 50', 'NSE:NIFTY FIN SERVICE', 'BSE:SENSEX') for the underlying."""
    from config import settings
    norm = settings.normalize_index_name(underlying or settings.UNDERLYING)
    return INDEX_EXCHANGE_SYMBOLS.get(norm, "BSE:SENSEX")


# Market session: only candles at or after 09:15 IST are valid trading data.
_SESSION_START_HOUR = 9
_SESSION_START_MINUTE = 15

_INTERVAL_MINUTES = {"minute": 1, "3minute": 3, "5minute": 5, "10minute": 10,
                     "15minute": 15, "30minute": 30, "60minute": 60}


def is_still_forming(candle_start: datetime, interval: str, now: datetime) -> bool:
    """True if the candle opened at *candle_start* has not closed yet at *now*.

    Kite returns the in-progress candle on a mid-candle restart. The live aggregator
    rebuilds that same bucket from ticks, so seeding it duplicates the timestamp
    (an extra close in ER/ADX/ATR) and carries a partial OHLC.
    """
    minutes = _INTERVAL_MINUTES.get(interval)
    if not minutes:
        return False
    return candle_start.replace(tzinfo=None) + timedelta(minutes=minutes) > now.replace(tzinfo=None)


def fetch_historical_candles(
    instrument_token: int,
    interval: str,  # "minute", "5minute", "15minute"
    days_back: int = 5,
) -> list[Candle]:
    """
    Fetch historical candles from Zerodha and return in chronological order.
    *days_back* determines how far back to go.  5 trading days is sufficient
    to warm up EMA21 on 5-minute and 15-minute timeframes.

    Pre-market candles (before 09:15 IST) are filtered out — Zerodha can
    return pre-open auction data which must not seed the EMA indicators.
    """
    kite = get_kite()
    to_date = datetime.now(IST).replace(tzinfo=None)
    from_date = to_date - timedelta(days=days_back)

    try:
        records = kite.historical_data(
            instrument_token=instrument_token,
            from_date=from_date.strftime("%Y-%m-%d %H:%M:%S"),
            to_date=to_date.strftime("%Y-%m-%d %H:%M:%S"),
            interval=interval,
        )
    except Exception as exc:
        exc_str = str(exc).lower()
        is_auth = any(k in exc_str for k in (
            "tokenexception", "invalid token", "token is invalid",
            "session expired", "unauthorised", "unauthorized", "403",
        ))
        if is_auth:
            logger.error(
                "Kite session expired — cannot load historical data. "
                "Re-authenticate via the dashboard Login button."
            )
        else:
            logger.error("Failed to fetch historical data for token %d: %s", instrument_token, exc)
        raise

    candles = []
    skipped = 0
    for r in records:
        ts = IST.localize(r["date"]) if r["date"].tzinfo is None else r["date"]
        # Drop any candle whose timestamp is before market open (09:15 IST).
        if (ts.hour, ts.minute) < (_SESSION_START_HOUR, _SESSION_START_MINUTE):
            skipped += 1
            continue
        if is_still_forming(ts, interval, to_date):
            continue
        candles.append(Candle(
            timestamp=ts,
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=int(r.get("volume", 0)),
        ))

    if skipped:
        logger.info(
            "Filtered %d pre-market candles (before 09:15) from historical data.", skipped,
        )
    log_event(logger, "HISTORICAL_CANDLES_LOADED", interval=interval, count=len(candles))
    return candles


def fetch_previous_day_hl(instrument_token: int) -> tuple[float | None, float | None, float | None]:
    """
    Return (prev_day_high, prev_day_low, prev_day_close) for the most recent completed trading day.

    Fetches the last 7 calendar days of daily candles and returns the HIGH, LOW and CLOSE of the
    most recent day that is strictly before today.  Returns (None, None, None)
    on any error or if no prior-day data is available.
    """
    from datetime import date as _date
    kite = get_kite()
    to_date   = datetime.now(IST).replace(tzinfo=None)
    from_date = to_date - timedelta(days=7)   # 7 calendar days covers weekends
    try:
        records = kite.historical_data(
            instrument_token=instrument_token,
            from_date=from_date.strftime("%Y-%m-%d %H:%M:%S"),
            to_date=to_date.strftime("%Y-%m-%d %H:%M:%S"),
            interval="day",
        )
    except Exception as exc:
        logger.error("fetch_previous_day_hl failed: %s", exc)
        return None, None, None

    today = today_ist()
    # records are chronological oldest-first; find the last day before today
    prev = None
    for r in records:
        ts = IST.localize(r["date"]) if r["date"].tzinfo is None else r["date"]
        if ts.date() < today:
            prev = r
    if prev is None:
        logger.warning("fetch_previous_day_hl: no prior-day candle found.")
        return None, None, None

    pdh = float(prev["high"])
    pdl = float(prev["low"])
    pdc = float(prev["close"])
    src = "daily"

    # Kite's DAILY bar for the NSE indices (NIFTY / BANKNIFTY / FINNIFTY) can carry a bad
    # high/close (e.g. close == high above the real session high), which skews every pivot
    # level.  The session's own 1-minute candles (what TradingView plots) are the reference,
    # so rebuild H/L/C from them and keep the daily bar only as a fallback.
    try:
        _d = prev["date"].date() if hasattr(prev["date"], "date") else prev["date"]
        mins = kite.historical_data(
            instrument_token=instrument_token,
            from_date=f"{_d} 09:00:00",
            to_date=f"{_d} 16:00:00",
            interval="minute",
        )
        if mins:
            pdh = max(float(m["high"]) for m in mins)
            pdl = min(float(m["low"]) for m in mins)
            pdc = float(mins[-1]["close"])
            src = "1m"
    except Exception as exc:
        logger.warning("fetch_previous_day_hl: 1m rebuild failed (%s) - using daily bar", exc)

    log_event(logger, "PREV_DAY_HL_LOADED", pdh=pdh, pdl=pdl, pdc=pdc,
              date=str(prev["date"])[:10], src=src,
              daily_h=float(prev["high"]), daily_l=float(prev["low"]), daily_c=float(prev["close"]))
    return pdh, pdl, pdc


def fetch_daily_trend(instrument_token: int, ema_period: int = 20) -> str:
    """
    'UP' / 'DOWN' — the last COMPLETED session's close vs the EMA(ema_period)
    of daily closes; 'UNKNOWN' on any error or too little history.
    Fetches ~3x ema_period calendar days so the EMA is warmed up.
    """
    from strategies.trend_gate import daily_trend_from_closes
    to_date = datetime.now(IST).replace(tzinfo=None)
    from_date = to_date - timedelta(days=max(60, ema_period * 3))
    try:
        records = get_kite().historical_data(
            instrument_token=instrument_token,
            from_date=from_date.strftime("%Y-%m-%d %H:%M:%S"),
            to_date=to_date.strftime("%Y-%m-%d %H:%M:%S"),
            interval="day",
        )
    except Exception as exc:
        logger.error("fetch_daily_trend failed: %s", exc)
        return "UNKNOWN"
    today = datetime.now(IST).date()
    closes = [float(r["close"]) for r in records
              if (IST.localize(r["date"]) if r["date"].tzinfo is None else r["date"]).date() < today]
    trend = daily_trend_from_closes(closes, ema_period)
    log_event(logger, "DAILY_TREND_LOADED", trend=trend, sessions=len(closes),
              last_close=closes[-1] if closes else None, ema_period=ema_period)
    return trend


# ── Pivot-level dataclass ─────────────────────────────────────────────────────

from dataclasses import dataclass


@dataclass(frozen=True)
class PivotLevels:
    """Pivot levels computed from the previous day's OHLC.
    Supports Fibonacci and Traditional floor formulas up to S5 / R5.
    """
    pivot: float
    r1: float
    r2: float
    r3: float
    s1: float
    s2: float
    s3: float
    prev_high: float
    prev_low:  float
    prev_close: float
    r4: float = 0.0
    r5: float = 0.0
    s4: float = 0.0
    s5: float = 0.0


def compute_pivot_levels(
    high: float,
    low: float,
    close: float,
    formula: str | None = None,
) -> PivotLevels:
    """
    Compute pivot levels from high, low, close using either FIBONACCI (default)
    or TRADITIONAL floor pivot formula, including extended levels S4, S5, R4, R5.

    Fibonacci formula:
        Range = H - L
        P  = (H + L + C) / 3
        R1 = P + 0.382 * Range
        R2 = P + 0.618 * Range
        R3 = P + 1.000 * Range
        R4 = P + 1.272 * Range
        R5 = P + 1.618 * Range
        S1 = P - 0.382 * Range
        S2 = P - 0.618 * Range
        S3 = P - 1.000 * Range
        S4 = P - 1.272 * Range
        S5 = P - 1.618 * Range

    Traditional formula:
        P  = (H + L + C) / 3
        R1 = 2P - L
        R2 = P + (H - L)
        R3 = H + 2*(P - L)
        R4 = R3 + (H - L)
        R5 = R4 + (H - L)
        S1 = 2P - H
        S2 = P - (H - L)
        S3 = L - 2*(H - P)
        S4 = S3 - (H - L)
        S5 = S4 - (H - L)
    """
    from config import settings
    formula_mode = (formula or getattr(settings, "PIVOT_FORMULA", "FIBONACCI")).upper()

    H = float(high)
    L = float(low)
    C = float(close)
    P = (H + L + C) / 3.0
    rng = H - L

    if formula_mode == "TRADITIONAL":
        r1 = 2 * P - L
        r2 = P + rng
        r3 = H + 2 * (P - L)
        r4 = r3 + rng
        r5 = r4 + rng
        s1 = 2 * P - H
        s2 = P - rng
        s3 = L - 2 * (H - P)
        s4 = s3 - rng
        s5 = s4 - rng
    else:  # FIBONACCI
        r1 = P + 0.382 * rng
        r2 = P + 0.618 * rng
        r3 = P + 1.000 * rng
        r4 = P + 1.272 * rng
        r5 = P + 1.618 * rng
        s1 = P - 0.382 * rng
        s2 = P - 0.618 * rng
        s3 = P - 1.000 * rng
        s4 = P - 1.272 * rng
        s5 = P - 1.618 * rng

    return PivotLevels(
        pivot      = round(P, 2),
        r1         = round(r1, 2),
        r2         = round(r2, 2),
        r3         = round(r3, 2),
        s1         = round(s1, 2),
        s2         = round(s2, 2),
        s3         = round(s3, 2),
        prev_high  = H,
        prev_low   = L,
        prev_close = C,
        r4         = round(r4, 2),
        r5         = round(r5, 2),
        s4         = round(s4, 2),
        s5         = round(s5, 2),
    )


def fetch_pivot_levels(instrument_token: int, formula: str | None = None) -> PivotLevels | None:
    """
    Compute pivot levels from the previous completed trading day.

    Returns None on any error or if no prior-day data is available.
    """
    from datetime import date as _date
    kite      = get_kite()
    to_date   = datetime.now(IST).replace(tzinfo=None)
    from_date = to_date - timedelta(days=7)
    try:
        records = kite.historical_data(
            instrument_token=instrument_token,
            from_date=from_date.strftime("%Y-%m-%d %H:%M:%S"),
            to_date=to_date.strftime("%Y-%m-%d %H:%M:%S"),
            interval="day",
        )
    except Exception as exc:
        logger.error("fetch_pivot_levels failed: %s", exc)
        return None

    today = today_ist()
    prev  = None
    for r in records:
        ts = IST.localize(r["date"]) if r["date"].tzinfo is None else r["date"]
        if ts.date() < today:
            prev = r
    if prev is None:
        logger.warning("fetch_pivot_levels: no prior-day candle found.")
        return None

    levels = compute_pivot_levels(
        float(prev["high"]),
        float(prev["low"]),
        float(prev["close"]),
        formula=formula,
    )
    log_event(
        logger, "PIVOT_LEVELS_LOADED",
        date=str(prev["date"])[:10],
        P=levels.pivot, R1=levels.r1, R2=levels.r2, R3=levels.r3,
        S1=levels.s1,  S2=levels.s2,  S3=levels.s3,
    )
    return levels
