"""Paper replay of KZ Magnet using OANDA XAUUSD M15, H1 and M5 CSVs.

Example from the repository root:
    PYTHONPATH=backend python backend/tools/replay_kz_magnet.py --m15 M15.csv \
        --h1 H1.csv --m5 M5.csv --start 2026-09-01 --end 2026-12-03 --cost 1

The end date is exclusive. Supply the original backend on PYTHONPATH and
--legacy-telegram for the old detector with its observed 20-point ATR fallback.
News is assumed clear. Model one watch per target session at the next M5 open.
Exit at TP1, the protective stop, or session end. Ambiguous bars hit the stop
first. Missing prices and invalid plans have separate counts.
"""
import argparse
import csv
import json
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from services import kz_magnet_strategy as magnet


@dataclass
class Bar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


def read_bars(path):
    with path.open() as source:
        return sorted((
            Bar(datetime.fromisoformat(r["datetime"]).astimezone(timezone.utc),
                *(float(r[k]) for k in ("open", "high", "low", "close", "volume")))
            for r in csv.DictReader(source)
        ), key=lambda bar: bar.time)


def outcome(plan, quotes, when, end, cost):
    sign = 1 if plan.direction == "BUY" else -1
    if sign * (plan.entry - plan.sl) <= 0 or sign * (plan.tp1 - plan.entry) <= 0:
        return "invalid", None
    first = quotes.get(when)
    if first is None:
        return "missing", None
    entry = first.open
    risk = sign * (entry - plan.sl)
    if risk <= 0 or sign * (plan.tp1 - entry) <= 0:
        return "gap_at_entry", None
    for step in range((end - when) // timedelta(minutes=5)):
        bar = quotes.get(when + step * timedelta(minutes=5))
        if bar is None:
            return "missing", None
        stop_hit = bar.low <= plan.sl if sign == 1 else bar.high >= plan.sl
        target_hit = bar.high >= plan.tp1 if sign == 1 else bar.low <= plan.tp1
        if stop_hit:
            exit_price = min(bar.open, plan.sl) if sign == 1 else max(bar.open, plan.sl)
            return "stop", (sign * (exit_price - entry) - cost) / risk
        if target_hit:
            return "tp1", (sign * (plan.tp1 - entry) - cost) / risk
    return "expiry", (sign * (bar.close - entry) - cost) / risk


def replay(args):
    hours = read_bars(args.h1)
    hour_times = [b.time for b in hours]
    quotes = {b.time: b for b in read_bars(args.m5)}
    days = defaultdict(list)
    for bar in read_bars(args.m15):
        if args.start <= bar.time.date() < args.end and bar.time.weekday() < 5:
            days[bar.time.date()].append(bar)
    results = defaultdict(list)
    windows = sorted({(chain[4], chain[5]) for chain in magnet.MAGNET_CHAINS})
    for day, bars in days.items():
        for start_hour, end_hour in windows:
            start = datetime.combine(day, time(start_hour), timezone.utc)
            end = start.replace(hour=end_hour)
            for minutes in (15, 30, 45):
                when = start + timedelta(minutes=minutes)
                available = [b for b in bars if b.time + timedelta(minutes=15) <= when]
                if args.legacy_telegram:
                    atr = 20.0
                else:
                    i = bisect_right(hour_times, when - timedelta(hours=1))
                    atr = magnet.completed_hourly_atr(hours[max(0, i-15):i], when)
                plan = magnet.detect_kz_magnet(available, now=when, atr_h1=atr)
                if plan:
                    trade = outcome(plan, quotes, when, end, args.cost)
                    for group in ("all", plan.direction, plan.target_kz):
                        results[group].append(trade)
                    break
    report = {}
    for group, trades in results.items():
        counts = Counter(result for result, _ in trades)
        settled = [r for _, r in trades if r is not None]
        report[group] = {
            "plans": len(trades), "outcomes": dict(counts), "settled": len(settled),
            "tp1_pct": round(100 * counts["tp1"] / len(settled), 1) if settled else None,
            "mean_net_r": round(sum(settled) / len(settled), 3) if settled else None,
        }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for tf in ("m15", "h1", "m5"):
        parser.add_argument(f"--{tf}", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--cost", type=float, default=1.0, help="Round-trip USD per ounce")
    parser.add_argument("--legacy-telegram", action="store_true")
    args = parser.parse_args()
    if args.start >= args.end or args.cost < 0:
        parser.error("Use start < end and a nonnegative round-trip cost.")
    print(json.dumps(replay(args), indent=2))
