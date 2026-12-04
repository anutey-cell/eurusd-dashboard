"""Paired, read-only XAU/USD paper replay. All timestamps are UTC bar opens."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite
from types import SimpleNamespace

from services.vp_trap_scoring import MarketContext, _score_market_structure, valid_trade_plan

M15 = timedelta(minutes=15)
H1 = timedelta(hours=1)
HOLD = timedelta(hours=8)
ARMS = ("baseline", "room_only", "hourly_and_room", "price_retest")
CLOSED = {"TP1", "STOP", "TIMEOUT"}
FORWARD_START = datetime(2026, 12, 4, tzinfo=timezone.utc)


def utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)


def next_boundary(t: datetime, period: timedelta) -> datetime:
    midnight = t.replace(hour=0, minute=0, second=0, microsecond=0)
    remainder = (t - midnight) % period
    return t if not remainder else t + period - remainder


@dataclass(frozen=True)
class Bar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


class Series:
    def __init__(self, bars, step):
        self.step = step
        self.bars = sorted(bars, key=lambda bar: bar.time)
        self.times = [bar.time for bar in self.bars]
        if len(self.times) != len(set(self.times)):
            raise ValueError("Duplicate candle timestamp")
        for b in self.bars:
            if not all(isfinite(x) for x in (b.open, b.high, b.low, b.close, b.volume)):
                raise ValueError(f"Non-finite candle at {b.time}")
            if not (0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high) or b.volume < 0:
                raise ValueError(f"Invalid OHLC or volume at {b.time}")

    def at(self, t):
        i = bisect_left(self.times, t)
        return self.bars[i] if i < len(self.times) and self.times[i] == t else None

    def closed(self, t, n):
        last = bisect_right(self.times, t - self.step)
        return self.bars[max(0, last - n):last]

    def covers(self, start, end):
        """A fixed observation window, independent of whether a target was hit early."""
        return all(self.at(start + i * self.step) is not None
                   for i in range((end - start) // self.step))

    def window(self, start, end):
        return self.bars[bisect_left(self.times, start):bisect_left(self.times, end)]


@dataclass(frozen=True)
class Watch:
    id: str
    time: datetime
    side: str
    setup: str
    score: int
    entry: float
    stop: float
    tp1: float | None
    tp2: float | None
    tp3: float | None

    @property
    def sign(self):
        return 1 if self.side == "BUY" else -1

    def valid(self):
        return valid_trade_plan(self.side, dict(entry=self.entry, sl=self.stop,
                                                tp1=self.tp1, tp2=self.tp2, tp3=self.tp3))


def unique_watches(watches):
    """One economic plan per quarter-hour, regardless of the number of tagged levels."""
    seen = set()
    unique = []
    for w in sorted(watches, key=lambda w: w.time):
        bar = w.time.replace(minute=15 * (w.time.minute // 15), second=0, microsecond=0)
        key = (bar, w.side, w.entry, w.stop, w.tp1, w.tp2, w.tp3)
        if key not in seen:
            unique.append(w)
            seen.add(key)
    return unique


@dataclass(frozen=True)
class Result:
    status: str
    reason: str = ""
    entry_time: datetime | None = None
    entry: float | None = None
    exit_bar: datetime | None = None
    exit_price: float | None = None
    net_r: float | None = None
    ambiguous: bool = False


def touched(w, bar):
    if w.side == "BUY":
        return bar.low <= w.stop, bar.high >= w.tp1
    return bar.high >= w.stop, bar.low <= w.tp1


def quote_limit(w, cost):
    """Maximum BUY or minimum SELL quote giving net room of 1R / 1.8R."""
    target1_bound = (w.tp1 + w.stop) / 2
    target2_bound = (w.tp2 + 1.8 * w.stop) / 2.8
    bound = min(target1_bound, target2_bound) if w.side == "BUY" else max(target1_bound, target2_bound)
    return bound - w.sign * cost


def price_retest(w, start, prices, cost):
    # Check executable opens only, without assuming passive intrabar fills.
    for delay in (timedelta(0), M15, 2 * M15):
        at = start + delay
        result = enter(w, at, prices, cost, True)
        if result.reason != "insufficient target room after costs":
            return result
        if delay < 2 * M15:
            for i in range(M15 // prices.step):
                b = prices.at(at + i * prices.step)
                if b is None:
                    return Result("UNRESOLVED", "gap while waiting for price")
                if any(touched(w, b)):
                    return Result("SKIP", "original bracket reached while waiting for price")
    return Result("SKIP", "price limit expired")


def enter(w, at, prices, cost, require_room):
    first = prices.at(at)
    if first is None:
        return Result("UNRESOLVED", "missing entry candle")
    sign = w.sign
    fill = first.open + sign * cost
    risk = sign * (fill - w.stop)
    # Crossing an original barrier at the raw open cancels the setup before entry.
    if min(sign * (first.open - w.stop), sign * (w.tp1 - first.open), risk) <= 0:
        return Result("SKIP", "entry outside original bracket")
    if require_room and sign * (first.open - quote_limit(w, cost)) > 1e-9:
        return Result("SKIP", "insufficient target room after costs")
    if sign * (w.tp1 - fill) <= 0:
        return Result("SKIP", "first target inside execution cost")

    t = at
    while t < at + HOLD:
        b = prices.at(t)
        if b is None:
            return Result("UNRESOLVED", "incomplete price path", at, fill)
        stop, target = touched(w, b)
        ambiguous = False
        # An opening gap has known priority over the later OHLC extremes.
        if sign * (b.open - w.stop) <= 0:
            status, price = "STOP", b.open
        elif sign * (b.open - w.tp1) >= 0:
            status, price = "TP1", w.tp1
        elif stop:
            status, price, ambiguous = "STOP", w.stop, target
        elif target:
            status, price = "TP1", w.tp1
        elif t + prices.step == at + HOLD:
            status, price = "TIMEOUT", b.close
        else:
            t += prices.step
            continue
        return Result(status, "", at, fill, t, price, sign * (price - fill) / risk, ambiguous)
    raise AssertionError("holding period must be a multiple of the price interval")


def replay(w, prices, hours, cost=2.0):
    if not isfinite(cost) or cost < 0:
        raise ValueError("Cost must be finite and nonnegative")
    if not w.valid():
        return dict.fromkeys(ARMS, Result("INVALID", "original stop or targets out of order"))
    start = next_boundary(w.time, prices.step)
    if start != w.time:
        emitting_bar = prices.at(start - prices.step)
        if emitting_bar is None:
            return dict.fromkeys(ARMS, Result("UNRESOLVED", "no alert candle"))
        if any(touched(w, emitting_bar)):
            return dict.fromkeys(ARMS, Result("UNRESOLVED", "barrier in partly elapsed alert candle"))
    baseline = enter(w, start, prices, cost, False)
    room = enter(w, start, prices, cost, True)
    confirm = next_boundary(w.time, H1)
    hourly = None
    # Read only completed candles between the watch and the single decision time.
    for i in range((confirm - start) // prices.step):
        b = prices.at(start + i * prices.step)
        if b is None:
            hourly = Result("UNRESOLVED", "gap before confirmation")
            break
        if any(touched(w, b)):
            hourly = Result("SKIP", "original stop or target touched before confirmation")
            break
    if hourly is None:
        history = hours.closed(confirm, 8)
        if len(history) != 8 or history[-1].time + H1 != confirm:
            hourly = Result("UNRESOLVED", "missing closed hourly context")
        else:
            ctx = MarketContext(confirm, history[-1].close, 0, history, [])
            score, _ = _score_market_structure(SimpleNamespace(level_side=w.side), ctx, 15)
            hourly = (enter(w, confirm, prices, cost, True) if score == 15
                      else Result("SKIP", "no full hourly structure confirmation"))
    return dict(baseline=baseline, room_only=room, hourly_and_room=hourly,
                price_retest=price_retest(w, start, prices, cost))


def summarize(rows):
    """Use the same resolved baseline opportunities for all comparisons."""
    paired = [(w, a) for w, a in rows if a["baseline"].status in CLOSED and
              all(r.status in CLOSED or r.status == "SKIP" for r in a.values())]
    out = {}
    for arm in ARMS:
        filled = [a[arm] for _, a in paired if a[arm].status in CLOSED]
        counts = Counter(r.status for r in filled)
        net = sum(r.net_r for r in filled)
        out[arm] = {
            "filled": len(filled), "tp1": counts["TP1"], "stops": counts["STOP"],
            "timeouts": counts["TIMEOUT"],
            "tp1_rate_pct": round(100 * counts["TP1"] / len(filled), 1) if filled else None,
            "mean_net_r": round(net / len(filled), 3) if filled else None,
            "net_r_per_opportunity": round(net / len(paired), 3) if paired else None,
            "missed_baseline_tp1": sum(a["baseline"].status == "TP1" and a[arm].status == "SKIP" for _, a in paired),
            "avoided_baseline_stops": sum(a["baseline"].status == "STOP" and a[arm].status == "SKIP" for _, a in paired),
            "ambiguous_stop_first": sum(r.ambiguous for r in filled),
        }
    return {"unique": len(rows), "paired": len(paired), "arms": out,
            "status_counts_all": {arm: dict(Counter(a[arm].status for _, a in rows)) for arm in ARMS}}
