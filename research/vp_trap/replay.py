"""Paper comparison on recorded VP alerts and an optional completed-bar reconstruction.

Run with PYTHONPATH=backend. See research/vp_trap/README.md for inputs and units.
"""
from __future__ import annotations

import argparse
import csv
import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from paper import (FORWARD_START, H1, HOLD, M15, Bar, Series, Watch,
                   next_boundary, quote_limit, replay, summarize, unique_watches, utc)
from services.strategist import _atr, _htf_bias_label
from services.vp_trap_scoring import MarketContext, score_zone
from services.vp_trap_state import STATE_TRIGGERED, scan_zone, zones_from_profile
from services.vp_trap_strategy import _prev_day_bounds_utc, compute_prev_day_profile

PERIODS = {"M15": M15, "H1": H1, "H4": 4 * H1, "D1": 24 * H1}
RECENT_START = utc("2026-11-01")
ARCHIVE_TEST_START = utc("2025-01-01")
ARCHIVE_TEST_END = utc("2026-01-01")


def read_series(path, step, as_of):
    bars = []
    with path.open(newline="") as f:
        for row in csv.DictReader(f):
            if row["symbol"] != "OANDA:XAUUSD":
                raise ValueError(f"Expected OANDA:XAUUSD in {path}")
            t = utc(row["datetime"])
            if t + step <= as_of:
                bars.append(Bar(t, *(float(row[k]) for k in ("open", "high", "low", "close", "volume"))))
    if not bars:
        raise ValueError(f"No completed candles in {path} for the requested as-of time")
    return Series(bars, step)


def read_alerts(path, as_of):
    with path.open() as f:
        rows = json.load(f)["data"]["signals"]
    return [Watch(str(r["id"]), utc(r["created_at"]), r["signal"], r["setup_type"],
                  r["score_total"], r["entry"], r["stop_loss"], r["tp1"], r["tp2"], r["tp3"])
            for r in rows if utc(r["created_at"]) <= as_of]


def reconstruct(series):
    """First qualifying plan per zone and UTC date, scored on M15 closes only.

    These are simulated watches. News and live liquidity snapshots aren't archived.
    """
    m15, h1, h4, d1 = (series[t] for t in PERIODS)
    last_date = None
    profile = None
    seen = set()
    watches = []
    for bar in m15.bars:
        now = bar.time + M15
        if now.weekday() == 5 or (now.weekday() == 6 and now.hour < 22) or (now.weekday() == 4 and now.hour >= 21):
            continue
        if now.date() != last_date:
            last_date = now.date()
            seen.clear()
            prev_start, prev_end = _prev_day_bounds_utc(now)
            prev_hours = h1.window(prev_start, prev_end)
            prev_quarters = m15.window(prev_start, prev_end)
            profile = None
            if len(prev_hours) >= 16 and len(prev_quarters) >= 64:
                profile = compute_prev_day_profile(prev_hours, prev_quarters, reference_time=now)
                if profile:
                    profile.computed_at = now
        if not profile:
            continue
        window = m15.window(prev_end, now)
        if not window:
            continue
        ctx = None
        for z in zones_from_profile(profile):
            if z.zone_id in seen:
                continue
            scan_zone(z, window, now_utc=now)
            if z.state != STATE_TRIGGERED:
                continue
            if ctx is None:
                hours = h1.closed(now, 100)
                h4s, days = h4.closed(now, 100), d1.closed(now, 30)
                if len(hours) < 15 or len(h4s) < 50 or len(days) < 20:
                    break
                atr = _atr([b.high for b in hours], [b.low for b in hours], [b.close for b in hours])
                ctx = MarketContext(now, bar.close, atr, hours, m15.closed(now, 100),
                                    d1_bias=_htf_bias_label([b.close for b in days], lookback=20),
                                    h4_bias=_htf_bias_label([b.close for b in h4s], lookback=50),
                                    volume_source=profile.volume_source)
            score, p = score_zone(z, profile, ctx, live_threshold=70, min_rr=1.8, countertrend_bonus=10)
            if score.would_fire:
                seen.add(z.zone_id)
                watches.append(Watch(f"{z.zone_id}-{now.date()}", now, z.level_side, z.level_type,
                                     score.total, p["entry"], p["sl"], p["tp1"], p["tp2"], p["tp3"]))
    return watches


def evaluate(watches, series, cost, execution_tf="M15"):
    rows = [(w, replay(w, series[execution_tf], series["H1"], cost)) for w in unique_watches(watches)]
    groups = {
        "all": rows,
        "archive_2025": [(w, a) for w, a in rows if ARCHIVE_TEST_START <= w.time
                         and w.time + 9 * H1 <= ARCHIVE_TEST_END],
        "pre_november": [(w, a) for w, a in rows if w.time < RECENT_START],
        "recent_historical": [(w, a) for w, a in rows if RECENT_START <= w.time < FORWARD_START],
        "prospective": [(w, a) for w, a in rows if w.time >= FORWARD_START],
    }
    # Separately check for outcome-dependent censoring near closures and feed gaps.
    # All models get enough price observations even if a particular trade exited early.
    prices = series[execution_tf]
    full = []
    for w, a in rows:
        start = next_boundary(w.time, prices.step)
        latest_entry = max(next_boundary(w.time, H1), start + 2 * M15)
        if prices.covers(start, latest_entry + HOLD):
            full.append((w, a))
    groups["complete_windows"] = full
    groups["archive_2025_complete_windows"] = [(w, a) for w, a in full if
                                                ARCHIVE_TEST_START <= w.time and w.time + 9 * H1 <= ARCHIVE_TEST_END]
    summaries = {
        name: {side: summarize([(w, a) for w, a in group if side == "both" or w.side == side])
               for side in ("both", "BUY", "SELL")}
        for name, group in groups.items()
    }
    details = []
    for watch, outcomes in rows:
        limit = quote_limit(watch, cost) if watch.valid() else None
        first_open = prices.at(next_boundary(watch.time, prices.step))
        details.append({
            **asdict(watch),
            "quote_limit": limit,
            "first_available_quote": first_open.open if first_open else None,
            "within_limit_at_published_entry": (watch.sign * (watch.entry - limit) <= 1e-9
                                                if limit is not None else None),
            "paper": {arm: asdict(result) for arm, result in outcomes.items()},
        })
    return {"raw_rows": len(watches), "summary": summaries, "watches": details}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--as-of", type=utc, default=datetime.now(timezone.utc))
    parser.add_argument("--reconstruct", action="store_true")
    parser.add_argument("--recorded-step", choices=("M1", "M5", "M15"), default="M1")
    parser.add_argument("--cost", type=float, default=2.0, help="Total adverse cost in USD per ounce per trade")
    args = parser.parse_args()
    series = {name: read_series(args.snapshot / f"{name}.csv", step, args.as_of)
              for name, step in PERIODS.items() if args.reconstruct or name in ("M15", "H1")}
    if args.recorded_step != "M15":
        step = timedelta(minutes=int(args.recorded_step[1:]))
        series[args.recorded_step] = read_series(args.snapshot / f"{args.recorded_step}.csv", step, args.as_of)
    raw = read_alerts(args.snapshot / "alerts.json", args.as_of)
    report = {"as_of_utc": args.as_of, "cost_usd_per_oz": args.cost, "prospective_start_utc": FORWARD_START,
              "coverage": {tf: {"bars": len(s.bars), "first_open": s.times[0], "last_open": s.times[-1]}
                           for tf, s in series.items()},
              "recorded_step": args.recorded_step,
              "recorded": evaluate(raw, series, args.cost, args.recorded_step)}
    source_file = args.snapshot / "source.json"
    if source_file.exists():
        report["snapshot_source"] = json.loads(source_file.read_text())
    if args.reconstruct:
        report["reconstructed"] = evaluate(reconstruct(series), series, args.cost)
    print(json.dumps(report, default=lambda dt: dt.isoformat(), allow_nan=False))


if __name__ == "__main__":
    main()
