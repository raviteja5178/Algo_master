"""
Pivot Reversal engine — a line-for-line port of the TradingView Pine script
"Pivot Reversal + SL & Targets [Visual]" (Pine v6).

Pine rules reproduced exactly
-----------------------------
* swh = ta.pivothigh(left, right) / swl = ta.pivotlow(left, right).  A pivot at
  bar k is only known `right` bars later.  A new swing high sets ``hprice`` and
  arms ``le`` ("long enabled"); a new swing low sets ``lprice`` and arms ``se``.
* BUY  = le and high > hprice and close > EMA(50) and pos <= 0
  SELL = se and low  < lprice and close < EMA(50) and pos >= 0
  A fired signal clears its own arm flag (``le`` / ``se``), so every swing level
  can trigger AT MOST ONE trade — this is what removes the repeated "false"
  signals the old swing mode produced.
* ``pos`` is Pine's own virtual position.  It only returns to 0 when Pine's
  virtual stop (opposite swing level, or ATR stop) or virtual T2 is hit, so a
  second BUY cannot fire while the chart is still "long" — exactly like the
  chart.  An opposite signal flips the position (reversal).
* entry = max(open, hprice) for BUY, min(open, lprice) for SELL — the BREAKOUT
  LEVEL, not the bar close.
* stop = opposite swing level (or entry -/+ atrMult*ATR when useAtrSl or the
  level is missing), risk = max(|entry - stop|, mintick), T1/T2 = entry +/-
  rr * risk.

Entry timing
------------
``on_bar_close`` is the literal Pine bar-close evaluation.  ``on_tick`` is the
real-time equivalent TradingView shows on the live bar: the signal is taken the
moment price breaks the level while price is on the correct side of the live
EMA, instead of waiting for the bar to close (which is up to 5 minutes and
~70 index points late).  Both paths share the same state, so one level can
never fire twice.

Interpretation notes (where the Pine reference is silent)
---------------------------------------------------------
* Pivot test: the centre bar must be strictly beyond every LEFT bar and at
  least as extreme as every RIGHT bar.  Strict-left stops a run of identical
  (flat / frozen) candles from creating a pivot on every bar.
* If the swing-level stop is on the wrong side of the entry (possible after a
  gap), the ATR stop is used instead of a zero-risk trade.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from market.candle_builder import Candle
from market.indicators import atr as atr_series, ema as ema_series

logger = logging.getLogger(__name__)

MINTICK = 0.05  # SENSEX index tick — Pine's syminfo.mintick floor on risk


def grid_ladder(levels, side: str, entry: float, atr: float,
                min_gap_atr: float = 0.0,
                band: tuple[float, float, float] | None = None,
                pad: bool = True,
                keep_near: bool = False) -> list[float]:
    """Every pivot-grid level ahead of ``entry`` in the trade direction, nearest first.

    CE -> P/R1..R5 above entry (ascending), PE -> P/S1..S5 below (descending).
    Levels closer than ``min_gap_atr`` x ATR are skipped so a level the price is
    already sitting on is not used as "Target 1".

    ``band`` = (min_gap, max_gap, avg_gap) in index points - the index's NORMAL gap between
    two pivot levels.  When given, the ladder is normalised (see ``_normalise_ladder``) so an
    unusually small / large gap on the day does not break the profit-lock relay.
    ``pad=False`` skips the average-step padding, so an empty result still means "no real
    pivot level ahead" (used by the re-entry room check).
    ``keep_near=True`` never drops the nearest level for being close to the entry: every pivot
    level ahead is a lock point, even one a few points away (the min-gap rules then only
    apply between the later levels).
    """
    names = ("pivot", "r1", "r2", "r3", "r4", "r5", "s1", "s2", "s3", "s4", "s5")
    grid = sorted({float(getattr(levels, n, 0.0) or 0.0) for n in names} - {0.0})
    gap = max(0.0, min_gap_atr) * max(0.0, atr)
    if band is not None:
        gap = max(gap, band[0])
    if keep_near:
        gap = 0.0
    if side == "CE":
        ahead = [lv for lv in grid if lv >= entry + max(gap, MINTICK)]
    else:
        ahead = sorted((lv for lv in grid if lv <= entry - max(gap, MINTICK)), reverse=True)
    if band is None:
        return ahead
    return _normalise_ladder(ahead, side, entry, band, min_levels=3 if pad else 0,
                             keep_first=keep_near)


def _normalise_ladder(ahead: list[float], side: str, entry: float,
                      band: tuple[float, float, float], min_levels: int = 3,
                      keep_first: bool = False) -> list[float]:
    """Make every step of the profit-lock ladder 'normal' for the index.

    * a level closer than ``min_gap`` to the previous lock point is dropped (too near),
    * a step wider than ``max_gap`` gets extra lock points every ``avg_gap`` points,
    * the ladder is padded with ``avg_gap`` steps until it has ``min_levels`` levels.
    The first step starts from ``entry`` so the first lock is also never absurdly far.
    """
    lo, hi, avg = band
    sgn = 1.0 if side == "CE" else -1.0
    out: list[float] = []
    prev = entry
    for lv in ahead:
        if abs(lv - prev) < lo and not (keep_first and not out):
            continue
        while abs(lv - prev) > hi:
            prev += sgn * avg
            out.append(round(prev, 2))
        out.append(lv)
        prev = lv
    while len(out) < min_levels:
        prev += sgn * avg
        out.append(round(prev, 2))
    return out


def grid_targets(levels, side: str, entry: float, atr: float,
                 min_gap_atr: float = 0.0,
                 band: tuple[float, float, float] | None = None,
                 keep_near: bool = False) -> tuple[float, float, float] | None:
    """Next three pivot-grid levels ahead of ``entry`` (T1, T2, T3).

    Returns None when fewer than three levels remain (caller falls back to ATR trail).
    """
    ahead = grid_ladder(levels, side, entry, atr, min_gap_atr, band, keep_near=keep_near)
    return (ahead[0], ahead[1], ahead[2]) if len(ahead) >= 3 else None


@dataclass(frozen=True)
class PineSignal:
    side: str          # "CE" (Pine BUY) | "PE" (Pine SELL)
    entry: float       # Pine entry reference: max(open, hprice) / min(open, lprice)
    stop: float        # Pine stop (opposite swing level or ATR stop)
    risk: float        # |entry - stop|, floored at MINTICK
    atr: float         # ATR(atr_period) used for the fallback stop / skip guard
    level: float       # the swing level that was broken
    bar_ts: datetime   # start of the 5m bar the signal belongs to
    source: str        # "TICK" | "BAR_CLOSE"


class PineReversalEngine:
    def __init__(
        self,
        left: int = 4,
        right: int = 2,
        ema_len: int = 50,
        rr_t1: float = 1.5,
        rr_t2: float = 2.5,
        use_atr_sl: bool = False,
        atr_mult: float = 1.5,
        atr_period: int = 14,
        day_reset: bool = True,
        carry: bool = False,
        resignal: str | bool = 'off',
        tick_ema_buf_atr: float = 0.0,
    ) -> None:
        # A tick preview only fires when price is on the right side of the live EMA by at
        # least this many ATRs.  Pine itself judges the EMA at the bar CLOSE; a tick that
        # merely brushes the EMA intrabar (and closes back above it) is not a Pine signal.
        self.tick_ema_buf_atr = max(0.0, float(tick_ema_buf_atr))
        # While the bot is flat, a fresh swing-level break on the SAME side as Pine's still-open
        # virtual position (e.g. a 12:05 breakout after the 09:50 trade exited on its trail):
        #   'off'  - blocked (pure Pine rule)
        #   'best' - tradeable only once price also passes the previous trade's best price
        #   'any'  - tradeable on any fresh break
        # Each swing level still fires at most once (le / se are consumed).
        self.resignal = self.norm_resignal(resignal)
        self._last_best: dict[str, float | None] = {'CE': None, 'PE': None}
        # True  = each session starts flat (bot-only behaviour).
        # False = the virtual position carries across sessions like the TradingView chart.
        self.day_reset = day_reset
        # Only with day_reset=False: a carried swing (a) arms ONE continuation entry per
        # session (price must break the previous session's extreme in the swing direction
        # with the EMA agreeing) and (b) does not block a fresh same-side break today
        # while the bot itself is flat (see ``bot_flat``).
        self.carry = bool(carry) and not day_reset
        # Set by the caller before each on_tick / on_bar_close: True when the real
        # account has no open position.  False during warm_up / restore replays.
        self.bot_flat = False
        self.left = max(1, int(left))
        self.right = max(1, int(right))
        self.ema_len = int(ema_len)
        self.rr_t1 = rr_t1
        self.rr_t2 = rr_t2
        self.use_atr_sl = use_atr_sl
        self.atr_mult = atr_mult
        self.atr_period = atr_period
        self._k = 2.0 / (self.ema_len + 1) if self.ema_len > 0 else 0.0

        # Pine `var` state
        self.hprice: float | None = None
        self.lprice: float | None = None
        self.le = False
        self.se = False
        self.pos = 0                       # 1 long, -1 short, 0 flat (virtual)
        self.v_sl: float | None = None
        self.v_t1: float | None = None
        self.v_t2: float | None = None

        # one in-swing re-entry per side (see arm_reentry)
        self.reentry: dict | None = None
        self._re_used = {"CE": False, "PE": False}
        self._re_try_bar: datetime | None = None

        # Bar-close commit: Pine state (pos / le / se / stop / T2) changes ONLY when a bar
        # closes.  A tick merely PREVIEWS the signal so the order can go out early.
        self._tick_seen: set = set()          # (side, level) previewed in the forming bar
        self._tick_seen_bar: datetime | None = None
        self._tick_taken: set = set()         # (side, bar_ts) the bot really entered on a tick
        self._extra_used: set = set()         # (side, level) already used by a carry / resignal entry

        self._undo: dict | None = None        # pre-commit state of the last _open (see uncommit)
        self._pos_day: date | None = None     # session in which the current `pos` was opened
        self._day_hi: float | None = None     # running high / low of the current session
        self._day_lo: float | None = None
        self._prev_hi: float | None = None    # previous session's high / low
        self._prev_lo: float | None = None

        self._day = None                      # session date of the last bar seen
        self._ema_prev: float | None = None   # EMA at the last completed bar
        self._atr_prev: float | None = None   # ATR at the last completed bar
        self._last_ts: datetime | None = None
        self._index = -1

    @staticmethod
    def norm_resignal(v) -> str:
        s = str(v).strip().lower()
        if s in ('best', 'any'):
            return s
        return 'any' if s in ('true', '1', 'yes', 'on') else 'off'

    @classmethod
    def from_settings(cls, settings) -> "PineReversalEngine":
        return cls(
            left=settings.PIVOT_PINE_LEFT,
            right=settings.PIVOT_PINE_RIGHT,
            ema_len=settings.PIVOT_PINE_EMA,
            rr_t1=settings.PIVOT_PINE_RR_T1,
            rr_t2=settings.PIVOT_PINE_RR_T2,
            use_atr_sl=settings.PIVOT_PINE_USE_ATR_SL,
            atr_mult=settings.PIVOT_PINE_ATR_MULT,
            atr_period=settings.PIVOT_ATR_PERIOD,
            day_reset=settings.PIVOT_PINE_DAY_RESET,
            carry=settings.PIVOT_PINE_CARRY,
            resignal=settings.PIVOT_PINE_RESIGNAL,
            tick_ema_buf_atr=getattr(settings, "PIVOT_PINE_TICK_EMA_BUF_ATR", 0.0),
        )

    # ── public API ────────────────────────────────────────────────────────────
    def warm_up(self, candles: Sequence[Candle]) -> None:
        """Replay history to rebuild Pine's `var` state.  Emits nothing."""
        self._reset()
        if not candles:
            return
        ema_arr = self._ema(candles)
        atr_arr = atr_series(candles, self.atr_period)
        for i in range(len(candles)):
            self._step(candles, i, ema_arr[i], atr_arr[i], "BAR_CLOSE")
        self._finish(candles, ema_arr, atr_arr)

    def rebuild(self, candles: Sequence[Candle]) -> None:
        """Re-derive Pine's state from corrected history, keeping the bot's own bookkeeping.

        Used after a feed outage once the tick-built candles were repaired from broker
        history: swing levels, arm flags and the virtual position come from the repaired
        bars, while what the bot itself already traded (tick entries, extra entries,
        re-entry allowance) is carried over so nothing fires twice.  Emits nothing.
        """
        keep = (self._tick_taken, self._extra_used, dict(self._re_used),
                dict(self._last_best), self.reentry, self._tick_seen, self._tick_seen_bar)
        self.warm_up(candles)
        (self._tick_taken, self._extra_used, self._re_used,
         self._last_best, self.reentry, self._tick_seen, self._tick_seen_bar) = keep

    def snapshot(self) -> dict:
        """JSON-able copy of Pine's `var` state, for restart recovery.

        warm_up() can only rebuild what completed bars imply.  A tick-fired
        breakout (or one the entry gate then blocked) flips `pos`/`le`/`se`
        intrabar and is NOT reproducible from candles, so a restart used to
        rewind the engine and change which entries fire afterwards.
        """
        return {
            "fp": self._fingerprint(),
            "hprice": self.hprice, "lprice": self.lprice,
            "le": self.le, "se": self.se, "pos": self.pos,
            "v_sl": self.v_sl, "v_t1": self.v_t1, "v_t2": self.v_t2,
            "reentry": self.reentry, "re_used": dict(self._re_used),
            "pos_day": self._pos_day.isoformat() if self._pos_day else None,
            "last_best": dict(self._last_best),
            "extra_used": [[s, p] for s, p in sorted(self._extra_used)],
            "tick_taken": [[s, t.isoformat()] for s, t in sorted(self._tick_taken)],
            "last_ts": self._last_ts.isoformat() if self._last_ts else None,
        }

    def restore(self, snap: dict, candles: Sequence[Candle]) -> bool:
        """Re-apply a snapshot taken by the previous process, then roll it
        forward over the completed bars that closed since (silently - a late
        signal is never traded).  Call after warm_up(); returns False and leaves
        the warm_up state untouched when the snapshot is unusable.

        Only a snapshot from the SAME session as the newest bar is accepted:
        an older one is just what warm_up already rebuilt from history.
        """
        if not snap or not candles or snap.get("fp") != self._fingerprint():
            return False
        try:
            last_ts = datetime.fromisoformat(snap["last_ts"])
            first, newest = candles[0].timestamp, candles[-1].timestamp
            if not (first <= last_ts <= newest):
                return False
            # With the daily reset on, only a same-session snapshot is usable (an older
            # one is just what warm_up already rebuilt).  Without it the position and an
            # armed re-entry legitimately carry overnight, so an earlier session is fine.
            if self.day_reset and last_ts.date() != newest.date():
                return False
            new = {k: snap[k] for k in ("hprice", "lprice", "le", "se", "pos",
                                        "v_sl", "v_t1", "v_t2")}
        except (KeyError, TypeError, ValueError):
            return False
        self.hprice, self.lprice = new["hprice"], new["lprice"]
        self.le, self.se, self.pos = bool(new["le"]), bool(new["se"]), int(new["pos"])
        self.v_sl, self.v_t1, self.v_t2 = new["v_sl"], new["v_t1"], new["v_t2"]
        self.reentry = snap.get("reentry")
        self._re_used = {"CE": False, "PE": False, **(snap.get("re_used") or {})}
        self._last_best = {'CE': None, 'PE': None, **(snap.get('last_best') or {})}
        try:
            self._extra_used = {(s, float(p)) for s, p in (snap.get("extra_used") or [])}
            self._tick_taken = {(s, datetime.fromisoformat(t)) for s, t in (snap.get("tick_taken") or [])}
        except (TypeError, ValueError):
            self._extra_used, self._tick_taken = set(), set()
        self._tick_seen, self._tick_seen_bar = set(), None
        try:
            self._pos_day = date.fromisoformat(snap["pos_day"]) if snap.get("pos_day") else None
        except ValueError:
            self._pos_day = None
        ema_arr = self._ema(candles)
        atr_arr = atr_series(candles, self.atr_period)
        for i, c in enumerate(candles):
            if c.timestamp > last_ts:
                self._step(candles, i, ema_arr[i], atr_arr[i], "BAR_CLOSE")
        self._finish(candles, ema_arr, atr_arr)
        return True

    # ── in-swing re-entry (one per side per swing) ────────────────────────────
    def arm_reentry(self, side: str, best: float) -> bool:
        """Arm ONE re-entry after the real trade exited on a trail / grid floor /
        break-even while Pine's swing is still alive (virtual position still on
        ``side`` and the Pine stop not hit).  Re-entry fires when price makes a new
        extreme beyond ``best`` (the trade's best price) - see on_reentry_tick.
        Pine's own state (pos / le / se) is untouched, so fresh signals still
        follow the TradingView rules exactly.
        """
        sign = 1 if side == "CE" else -1
        if self._re_used[side] or self.pos != sign or self.v_sl is None:
            return False
        self.reentry = {"side": side, "best": float(best), "stop": float(self.v_sl)}
        return True

    def on_reentry_tick(self, price: float, bar_ts: datetime | None) -> PineSignal | None:
        """Emit the armed re-entry (at most one attempt per 5m bar).

        Does NOT consume it - the caller calls confirm_reentry() once the order
        was really placed, so a blocked attempt (gate, cap) is retried next bar.
        """
        r = self.reentry
        if r is None or price <= 0 or self._atr_prev is None or bar_ts is None:
            return None
        self._roll_day(bar_ts)
        r = self.reentry                       # _roll_day clears it on a new session
        if r is None:
            return None
        side, sign = r["side"], (1 if r["side"] == "CE" else -1)
        if self.pos != sign or (price - r["stop"]) * sign <= 0:
            self.reentry = None                # swing over: Pine stop hit / flipped
            return None
        if self.ema_len > 0:
            if self._ema_prev is None:
                return None
            ema_live = self._k * price + (1.0 - self._k) * self._ema_prev
            if (price <= ema_live) if sign == 1 else (price >= ema_live):
                return None                    # direction no longer agrees
        if (price - r["best"]) * sign <= 0 or self._re_try_bar == bar_ts:
            return None
        self._re_try_bar = bar_ts
        return PineSignal(
            side=side, entry=round(price, 2), stop=round(r["stop"], 2),
            risk=round(max(abs(price - r["stop"]), MINTICK), 2),
            atr=round(self._atr_prev, 2), level=r["best"], bar_ts=bar_ts, source="REENTRY",
        )

    def confirm_reentry(self) -> None:
        """The re-entry order went through: this swing has used its one re-entry.

        A session-start CARRY continuation does not use up the in-swing re-entry
        allowance - a floor exit after it can still re-enter once.
        """
        if self.reentry is not None and not self.reentry.get("carry"):
            self._re_used[self.reentry["side"]] = True
        self.reentry = None

    def confirm_tick(self, sig: PineSignal) -> None:
        """The order for a TICK / RESIGNAL preview really went through: the bar-close
        evaluation of the same bar must not trade it a second time, and an armed
        in-swing re-entry on that side is no longer needed."""
        self._tick_taken.add((sig.side, sig.bar_ts))
        if sig.source == "RESIGNAL":
            self._extra_used.add((sig.side, round(float(sig.level), 2)))
        if self.reentry is not None and self.reentry["side"] == sig.side:
            self.reentry = None

    def _fingerprint(self) -> list:
        return [self.left, self.right, self.ema_len, self.rr_t1, self.rr_t2,
                self.use_atr_sl, self.atr_mult, self.atr_period, self.day_reset,
                self.carry, self.resignal, "bar-close-commit"]

    def on_bar_close(self, candles: Sequence[Candle]) -> PineSignal | None:
        """Evaluate the newly completed bar (candles[-1]) exactly as Pine does.

        Any earlier bar the engine has not seen yet (a missed callback) is
        replayed silently first, so Pine's pivot/arm/position state never skips
        a bar.  Only the newest bar can emit a signal.
        """
        if not candles:
            return None
        last = candles[-1]
        if self._last_ts is not None and last.timestamp <= self._last_ts:
            return None   # already processed (seed overlap / duplicate callback)
        ema_arr = self._ema(candles)
        atr_arr = atr_series(candles, self.atr_period)
        n = len(candles)
        start = 0
        if self._last_ts is not None:
            while start < n and candles[start].timestamp <= self._last_ts:
                start += 1
        for i in range(start, n - 1):
            self._step(candles, i, ema_arr[i], atr_arr[i], "BAR_CLOSE")
        sig = self._step(candles, n - 1, ema_arr[-1], atr_arr[-1], "BAR_CLOSE")
        self._finish(candles, ema_arr, atr_arr)
        return sig

    def on_tick(self, price: float, bar_open: float, bar_ts: datetime | None) -> PineSignal | None:
        """Real-time PREVIEW of the breakout on the forming bar.

        Pine only commits a signal when the bar closes, so this never changes
        pos / le / se / stop / T2 - it just lets the order go out up to 5 minutes
        early.  A preview that the bar close does not confirm leaves Pine's state
        exactly as the chart has it.  At most one preview per (side, level) per bar.
        """
        if price <= 0 or self._atr_prev is None or bar_ts is None:
            return None
        self._roll_day(bar_ts)
        if self.ema_len > 0:
            if self._ema_prev is None:
                return None
            ema_live = self._k * price + (1.0 - self._k) * self._ema_prev
            buf = self.tick_ema_buf_atr * self._atr_prev
            long_ok = price > ema_live + buf
            short_ok = price < ema_live - buf
        else:
            long_ok = short_ok = True
        open_ = bar_open if bar_open and bar_open > 0 else price

        if self.le and self.hprice is not None and price > self.hprice and long_ok:
            sig = self._preview("CE", price, open_, bar_ts)
            if sig is not None:
                return sig
        if self.se and self.lprice is not None and price < self.lprice and short_ok:
            return self._preview("PE", price, open_, bar_ts)
        return None

    def _preview(self, side: str, price: float, open_: float, bar_ts: datetime) -> PineSignal | None:
        sign = 1 if side == "CE" else -1
        level = self.hprice if sign == 1 else self.lprice
        if self._tick_seen_bar != bar_ts:
            self._tick_seen, self._tick_seen_bar = set(), bar_ts
        key = (side, round(level, 2))
        if key in self._tick_seen:
            return None
        if self.pos * sign <= 0:                       # Pine's own rule: pos <= 0 for a BUY
            source = "TICK"
        elif self._extra_ok(sign, price, level, bar_ts.date()):
            source = "RESIGNAL"                        # extra entry; Pine state untouched
        else:
            return None
        self._tick_seen.add(key)
        entry = max(open_, level) if sign == 1 else min(open_, level)
        return self._signal(side, entry, level, self._atr_prev, bar_ts, source)

    # ── internals ─────────────────────────────────────────────────────────────
    def _reset(self) -> None:
        self.hprice = self.lprice = None
        self.le = self.se = False
        self.pos = 0
        self._day = None
        self.v_sl = self.v_t1 = self.v_t2 = None
        self.reentry = None
        self._re_used = {"CE": False, "PE": False}
        self._re_try_bar = None
        self._tick_seen, self._tick_seen_bar = set(), None
        self._tick_taken, self._extra_used = set(), set()
        self._pos_day = None
        self._undo = None
        self._last_best = {'CE': None, 'PE': None}
        self._day_hi = self._day_lo = self._prev_hi = self._prev_lo = None
        self._ema_prev = self._atr_prev = None
        self._last_ts = None
        self._index = -1

    def _ema(self, candles: Sequence[Candle]) -> list[float | None]:
        if self.ema_len <= 0:
            return [None] * len(candles)
        return ema_series(candles, self.ema_len)

    def _finish(self, candles, ema_arr, atr_arr) -> None:
        self._ema_prev = ema_arr[-1]
        self._atr_prev = atr_arr[-1]
        self._last_ts = candles[-1].timestamp
        self._index = len(candles) - 1

    def _pivots(self, candles: Sequence[Candle], i: int) -> None:
        k = i - self.right
        lo = k - self.left
        if lo < 0:
            return
        ch, cl = candles[k].high, candles[k].low
        is_ph = is_pl = True
        for j in range(lo, i + 1):
            if j == k:
                continue
            if j < k:   # left bars: centre must be strictly beyond
                if candles[j].high >= ch:
                    is_ph = False
                if candles[j].low <= cl:
                    is_pl = False
            else:       # right bars: centre must be at least as extreme
                if candles[j].high > ch:
                    is_ph = False
                if candles[j].low < cl:
                    is_pl = False
            if not is_ph and not is_pl:
                return
        if is_ph:
            self.hprice, self.le = ch, True
        if is_pl:
            self.lprice, self.se = cl, True

    def _roll_day(self, ts: datetime) -> None:
        """New session.

        Swing levels and the le / se arm flags always carry over (a level consumed
        yesterday stays consumed, so a stale level cannot re-fire on the same side).

        day_reset=True : start FLAT - the virtual position, its stop/targets and any
        armed re-entry are dropped, so a trade that never hit stop/T2 before the close
        cannot block the first break of the new day.
        day_reset=False: the virtual position carries over exactly like the TradingView
        chart (Pine's `var` state never resets at the session boundary), and so does an
        armed in-swing re-entry.
        """
        day = ts.date()
        if self._day is not None and day != self._day:
            self._prev_hi, self._prev_lo = self._day_hi, self._day_lo
            self._day_hi = self._day_lo = None
            if self.day_reset:
                self.pos = 0
                self.v_sl = self.v_t1 = self.v_t2 = None
                self.reentry = None
            else:
                self._arm_carry()
        self._day = day

    def note_exit(self, side: str, best: float) -> None:
        """The real trade on `side` exited; remember how far it got (resignal='best')."""
        if side in self._last_best and best:
            self._last_best[side] = float(best)

    def _extra_ok(self, sign: int, px: float, level: float, day: date) -> bool:
        """A fresh same-side break while Pine is still 'in' that side and the bot is flat
        (the chart blocks it).  Allowed by resignal ('any', or 'best' = past the previous
        trade's best price) or by carry (the swing was opened in an EARLIER session, so
        yesterday's swing must not hide today's own levels).  Each level fires once and
        the trade never touches Pine's own state / stop / T2."""
        side = "CE" if sign == 1 else "PE"
        if not (self.bot_flat and self.pos == sign) or (side, round(level, 2)) in self._extra_used:
            return False
        if self.resignal == "any":
            return True
        if self.resignal == "best":
            b = self._last_best[side]
            if b is not None and (px - b) * sign > 0:
                return True
        return bool(self.carry and self._pos_day is not None and self._pos_day < day)

    def _arm_carry(self) -> None:
        """New session with a live carried swing: arm ONE continuation entry that fires
        when price breaks the previous session's extreme in the swing direction (EMA
        agrees, Pine stop not hit - all checked in on_reentry_tick).  An already armed
        in-swing re-entry is kept as it is."""
        if self.reentry is not None and not self.reentry.get("carry"):
            return
        self.reentry = None
        if not self.carry or self.pos == 0 or self.v_sl is None:
            return
        best = self._prev_hi if self.pos == 1 else self._prev_lo
        if best is None:
            return
        self.reentry = {"side": "CE" if self.pos == 1 else "PE", "best": float(best),
                        "stop": float(self.v_sl), "carry": True}

    def _step(self, candles, i, ema_i, atr_i, source) -> PineSignal | None:
        bar = candles[i]
        self._roll_day(bar.timestamp)
        self._day_hi = bar.high if self._day_hi is None else max(self._day_hi, bar.high)
        self._day_lo = bar.low if self._day_lo is None else min(self._day_lo, bar.low)
        self._pivots(candles, i)
        sig: PineSignal | None = None

        ready = atr_i is not None and (self.ema_len <= 0 or ema_i is not None)
        if ready:
            long_ok = self.ema_len <= 0 or bar.close > ema_i
            short_ok = self.ema_len <= 0 or bar.close < ema_i
            pos0 = self.pos     # Pine computes both signals before either executes
            bday = bar.timestamp.date()
            ts = bar.timestamp
            hit_hi = self.le and self.hprice is not None and bar.high > self.hprice and long_ok
            hit_lo = self.se and self.lprice is not None and bar.low < self.lprice and short_ok
            if hit_hi and pos0 <= 0:
                sig = self._open("CE", max(bar.open, self.hprice), self.hprice, atr_i, ts, source)
            elif hit_hi and self._extra_ok(1, bar.high, self.hprice, bday):
                sig = self._signal("CE", max(bar.open, self.hprice), self.hprice, atr_i, ts, "RESIGNAL")
            if hit_lo and pos0 >= 0:
                sig = self._open("PE", min(bar.open, self.lprice), self.lprice, atr_i, ts, source)
            elif hit_lo and self._extra_ok(-1, bar.low, self.lprice, bday):
                sig = self._signal("PE", min(bar.open, self.lprice), self.lprice, atr_i, ts, "RESIGNAL")
            if sig is not None and (sig.side, ts) in self._tick_taken:
                sig = None      # the bot already entered this one on the tick preview

        # Pine exit checking (same bar as the entry is checked too)
        if self.pos == 1 and self.v_sl is not None and (
                bar.low <= self.v_sl or bar.high >= self.v_t2):
            self.pos = 0
            self.reentry = None            # swing finished
        elif self.pos == -1 and self.v_sl is not None and (
                bar.high >= self.v_sl or bar.low <= self.v_t2):
            self.pos = 0
            self.reentry = None
        return sig

    def _calc(self, side: str, entry: float, atr_val: float) -> tuple[float, float, float, float]:
        """Pine's stop / risk / T1 / T2 for an entry at ``entry`` (no state change)."""
        if side == "CE":
            swing = self.lprice
            if self.use_atr_sl or swing is None or swing >= entry:
                stop = entry - self.atr_mult * atr_val
            else:
                stop = swing
            risk = max(entry - stop, MINTICK)
            return stop, risk, entry + self.rr_t1 * risk, entry + self.rr_t2 * risk
        swing = self.hprice
        if self.use_atr_sl or swing is None or swing <= entry:
            stop = entry + self.atr_mult * atr_val
        else:
            stop = swing
        risk = max(stop - entry, MINTICK)
        return stop, risk, entry - self.rr_t1 * risk, entry - self.rr_t2 * risk

    def _signal(self, side: str, entry: float, level: float, atr_val: float,
                ts: datetime, source: str) -> PineSignal:
        """Build a signal WITHOUT touching Pine's state (tick preview / extra entries)."""
        stop, risk, _, _ = self._calc(side, entry, atr_val)
        return PineSignal(
            side=side, entry=round(entry, 2), stop=round(stop, 2),
            risk=round(risk, 2), atr=round(atr_val, 2), level=level,
            bar_ts=ts, source=source,
        )

    def uncommit(self, sig: PineSignal) -> bool:
        """Undo the bar-close commit of ``sig`` (the bot did NOT trade it, e.g. an
        entry-time gate blocked it).  Re-arms the swing level and restores the virtual
        position / stop / targets from before the commit, so the level can still fire
        once the gate opens.  Only the most recent commit can be undone."""
        u = self._undo
        if u is None or u["side"] != sig.side or u["ts"] != sig.bar_ts:
            return False
        self._undo = None
        if sig.side == "CE":
            self.le = True
        else:
            self.se = True
        self.pos, self.v_sl, self.v_t1, self.v_t2 = u["pos"], u["v_sl"], u["v_t1"], u["v_t2"]
        self._pos_day, self._last_best = u["pos_day"], u["last_best"]
        self._re_used[sig.side] = u["re_used"]
        self.reentry = u["reentry"]
        return True

    def _open(self, side: str, entry: float, level: float, atr_val: float,
              ts: datetime, source: str) -> PineSignal:
        """Commit a Pine signal at bar close: flips pos, consumes the arm flag, sets stop/T1/T2."""
        self._undo = {
            "side": side, "ts": ts, "pos": self.pos, "v_sl": self.v_sl,
            "v_t1": self.v_t1, "v_t2": self.v_t2, "pos_day": self._pos_day,
            "last_best": dict(self._last_best), "re_used": self._re_used[side],
            "reentry": self.reentry,
        }
        self._pos_day = ts.date()
        self._last_best = {'CE': None, 'PE': None}   # new swing: previous trade's best no longer applies
        self._re_used[side] = False        # a fresh Pine signal = a new swing
        if self.reentry is not None and self.reentry["side"] == side:
            self.reentry = None
        stop, _risk, self.v_t1, self.v_t2 = self._calc(side, entry, atr_val)
        if side == "CE":
            self.pos = 1
            self.le = False
        else:
            self.pos = -1
            self.se = False
        self.v_sl = stop
        return self._signal(side, entry, level, atr_val, ts, source)
