"""
Killzone Magnet Strategy
========================

Trades price toward the PRIOR killzone's dPOC as a magnet, filtered by
Flux directional bias (from volume_pivot_flux).

Backtest evidence (see tools/backtest_killzone_liquidity.py) shows
these touch rates for prior-KZ POC magnets:

  london_kz  → overlap    85.5%     ← strongest
  london_pre → london_kz  80.0%
  overlap    → ny_kz      76.4%
  ny_kz      → ny_pm      64.8%
  london_kz  → ny_kz      60.0%

The strategy fires at the START of the target killzone if:

  1. Prior KZ has a well-formed profile (>=8 bars, VA width < threshold)
  2. Current price is >= min_distance_atr × ATR from the prior KZ POC
  3. Flux bias from the prior KZ does not STRONGLY oppose the magnet play
     (a strongly bullish flux says "don't fight the buying — no SELL back")
  4. News clear, weekend gate respected

Trade plan:
  Entry: latest completed M15 close inside the prior range, before the first
         touch of its POC. A break outside the range must close back inside.
  SL:    beyond the outermost prior-session or rejection extreme, with a
         0.15 × completed hourly ATR buffer.
  TP1:   prior KZ POC (the magnet)
  TP2:   VWAP (secondary magnet, computed from prior KZ)

Independent, signal-only research watches.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Optional

log = logging.getLogger(__name__)


# ── Chain of KZ transitions we trade (from backtest edge-ranking) ──────────
# (prior_kz, target_kz, prior_hour_lo, prior_hour_hi, target_hour_lo, target_hour_hi,
#  expected_touch_rate)
MAGNET_CHAINS = [
    ("london_kz",  "overlap",     7, 10, 10, 13, 85.5),
    ("london_pre", "london_kz",   6,  7,  7, 10, 80.0),
    ("overlap",    "ny_kz",      10, 13, 13, 16, 76.4),
    ("ny_kz",      "ny_pm",      13, 16, 16, 22, 64.8),
    ("london_kz",  "ny_kz",       7, 10, 13, 16, 60.0),
]

# Only trigger in the FIRST N minutes of the target KZ — otherwise the
# opportunity has passed as price moves further
TARGET_KZ_TRIGGER_WINDOW_MIN = 45
M15 = timedelta(minutes=15)
H1 = timedelta(hours=1)


# ── Data classes ────────────────────────────────────────────────────────────

@dataclass
class MagnetSetup:
    prior_kz:       str
    target_kz:      str
    prior_poc:      float
    prior_vwap:     Optional[float]
    prior_session_high: float
    prior_session_low:  float
    current_price:  float
    distance_pts:   float
    distance_atr:   float
    direction:      str            # BUY | SELL
    entry:          float
    sl:             float
    tp1:            float          # POC
    tp2:            Optional[float] # VWAP if available
    risk_pts:       float
    rr_tp1:         float
    rr_tp2:         float
    flux_bias:      float
    flux_label:     str
    flux_supports:  bool
    expected_touch: float          # from backtest
    trigger_time:   datetime
    reason:         str
    stop_reference: str
    stop_reference_price: float

    def to_dict(self) -> dict:
        d = asdict(self)
        d["trigger_time"] = self.trigger_time.isoformat() if self.trigger_time else None
        return d


# ── KZ bar filtering ────────────────────────────────────────────────────────

def _utc(t: datetime) -> datetime:
    return t.astimezone(timezone.utc) if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _completed_m15(candles: list, start: datetime, end: datetime) -> list:
    """Completed M15 bars in the window, in timestamp order."""
    count = (end - start) // M15
    last_close = start + count * M15
    bars = sorted((b for b in candles if start <= _utc(b.time) < last_close),
                  key=lambda b: _utc(b.time))
    # A gap can conceal a sweep or a target touch and makes the stop unreliable.
    if len(bars) != count or any(_utc(bar.time) != start + i * M15 for i, bar in enumerate(bars)):
        return []
    return bars


# ── Main detector ───────────────────────────────────────────────────────────

def detect_kz_magnet(
    candles_m15:      list,
    now:              Optional[datetime] = None,
    atr_h1:           Optional[float] = None,
    min_distance_atr: float = 0.6,        # ≥ 0.6×ATR from POC to trigger
    max_va_width_atr: float = 2.0,        # skip if prior KZ VA too wide (unreliable POC)
    news_clear:       bool  = True,
) -> Optional[MagnetSetup]:
    """
    Scan for an active magnet setup RIGHT NOW.

    Called on every strategist tick. Returns a MagnetSetup only when all
    filters pass; otherwise None. Deterministic + pure — same inputs give
    same output.
    """
    from services.volume_pivot_flux import (
        compute_vppp_flux, flux_supports_direction,
    )

    if not candles_m15 or not news_clear or atr_h1 is None or not isfinite(atr_h1) or atr_h1 <= 0:
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    now = _utc(now)

    current_hour = now.hour
    today = now.date()

    # Find the chain where we're INSIDE the target KZ's first trigger window
    for prior_name, target_name, p_lo, p_hi, t_lo, t_hi, expected_touch in MAGNET_CHAINS:
        if not (t_lo <= current_hour < t_hi):
            continue
        # Compute minutes-into-target-KZ
        target_start = datetime(today.year, today.month, today.day,
                                 t_lo, tzinfo=timezone.utc)
        minutes_in = (now - target_start) // timedelta(minutes=1)
        # Evaluate each completed bar, including the one closing at minute 45,
        # on the first scheduler tick after its close.
        if minutes_in > TARGET_KZ_TRIGGER_WINDOW_MIN:
            continue

        # Get prior-KZ bars for the SAME day (or previous if target opens at 0)
        prior_bars = _completed_m15(candles_m15, target_start.replace(hour=p_lo),
                                   target_start.replace(hour=p_hi))
        if len(prior_bars) < 8:
            continue

        # Compute prior-KZ profile + flux
        vppp = compute_vppp_flux(prior_bars)
        if vppp is None:
            continue

        va_width = vppp.r1 - vppp.s1
        if va_width > max_va_width_atr * atr_h1:
            # Prior VA too wide — POC is unreliable as magnet
            continue

        # Price and the rejection extreme must both be known at entry.
        current_bars = _completed_m15(candles_m15, target_start, now)
        if not current_bars:
            continue
        current_price = round(current_bars[-1].close, 2)
        if not vppp.session_low < current_price < vppp.session_high:
            continue
        tp1 = round(vppp.poc, 2)
        if any(b.low <= tp1 <= b.high for b in current_bars):
            continue

        distance_pts = current_price - tp1
        distance_atr = abs(distance_pts) / atr_h1
        if distance_atr < min_distance_atr:
            # Too close to POC — magnet already spent
            continue

        # Direction: mean-revert toward POC
        direction = "SELL" if distance_pts > 0 else "BUY"
        entry = current_price
        buffer = atr_h1 * 0.15

        if direction == "SELL":
            prior_extreme = vppp.session_high
            anchor = max(prior_extreme, max(b.high for b in current_bars))
            sl = round(anchor + buffer, 2)
            risk, reward = sl - entry, entry - tp1
            reference = "rejection high" if anchor > prior_extreme else "prior session high"
        else:
            prior_extreme = vppp.session_low
            anchor = min(prior_extreme, min(b.low for b in current_bars))
            sl = round(anchor - buffer, 2)
            risk, reward = entry - sl, tp1 - entry
            reference = "rejection low" if anchor < prior_extreme else "prior session low"

        # Compare signed, tick-rounded distances before rounding displayed R.
        risk, reward = round(risk, 2), round(reward, 2)
        if not (isfinite(risk) and isfinite(reward) and 0 < risk <= reward):
            continue

        # TP1 = POC magnet; TP2 = VWAP if it exists and is further along the path
        tp2 = None
        if vppp.pp and isfinite(vppp.pp):
            vwap = round(vppp.pp, 2)
            if (direction == "SELL" and vwap < tp1) or (direction == "BUY" and vwap > tp1):
                tp2 = vwap

        rr_tp1 = round(reward / risk, 2)
        rr_tp2 = round(abs(tp2 - entry) / risk, 2) if tp2 else 0.0

        # Flux check — permissive (doesn't require flux to actively support,
        # only requires flux to not STRONGLY oppose)
        flux_ok = flux_supports_direction(vppp.flux_bias, direction, threshold=0.20)

        if not flux_ok:
            # Flux strongly opposes the magnet play — skip
            continue

        return MagnetSetup(
            prior_kz=prior_name,
            target_kz=target_name,
            prior_poc=vppp.poc,
            prior_vwap=vppp.pp,
            prior_session_high=vppp.session_high,
            prior_session_low=vppp.session_low,
            current_price=round(current_price, 2),
            distance_pts=round(distance_pts, 2),
            distance_atr=round(distance_atr, 2),
            direction=direction,
            entry=round(entry, 2),
            sl=sl,
            tp1=tp1,
            tp2=tp2,
            risk_pts=round(risk, 2),
            rr_tp1=rr_tp1,
            rr_tp2=rr_tp2,
            flux_bias=vppp.flux_bias,
            flux_label=vppp.flux_label,
            flux_supports=flux_ok,
            expected_touch=expected_touch,
            trigger_time=_utc(current_bars[-1].time) + M15,
            stop_reference=reference,
            stop_reference_price=round(anchor, 2),
            reason=(
                f"{prior_name} POC ${vppp.poc:.2f} · price ${current_price:.2f} "
                f"({distance_atr:.1f}× ATR away) · "
                f"flux {vppp.flux_label} ({vppp.flux_bias:+.2f}) · "
                f"historical whole-session POC touch {expected_touch:.0f}%"
            ),
        )

    return None


# ── Convenience wrapper for live use ────────────────────────────────────────

def completed_hourly_atr(candles: list, now: datetime) -> Optional[float]:
    """Same 14 true ranges for the Telegram plan, dashboard and replay."""
    from services.strategist import _atr

    last_hour = _utc(now).replace(minute=0, second=0, microsecond=0) - H1
    bars = sorted((b for b in candles if _utc(b.time) <= last_hour), key=lambda b: _utc(b.time))[-15:]
    if (len(bars) != 15 or _utc(bars[-1].time) != last_hour
            or len({_utc(b.time) for b in bars}) != 15):
        return None
    atr = _atr([b.high for b in bars], [b.low for b in bars], [b.close for b in bars])
    return atr if isfinite(atr) and atr > 0 else None


def scan_for_magnet(
    verdict: Optional[dict], *, now: Optional[datetime] = None,
) -> tuple[Optional[float], Optional[MagnetSetup]]:
    """Read-only scan shared by the scheduler and dashboard."""
    from config import settings
    from data.candles import get_candles

    now = _utc(now or datetime.now(timezone.utc))
    atr = None
    try:
        hourly = get_candles(interval="H1", limit=30, pair="xauusd")
        if hourly.source.removesuffix("-cached") not in {"mt5", "tradingview"}:
            return None, None
        atr = completed_hourly_atr(hourly.candles, now)
        news_risk = ((verdict or {}).get("macro_context") or {}).get("news_risk")
        if atr is None or news_risk != "CLEAR":
            return atr, None
        m15 = get_candles(interval="M15", limit=200, pair="xauusd")
        if m15.source.removesuffix("-cached") not in {"mt5", "tradingview"}:
            return atr, None
        return atr, detect_kz_magnet(m15.candles, now=now, atr_h1=atr,
                                     min_distance_atr=settings.kz_magnet_min_distance_atr,
                                     max_va_width_atr=settings.kz_magnet_max_va_width_atr)
    except Exception as exc:
        log.warning("[kz_magnet] scan failed: %s", exc)
        return atr, None
