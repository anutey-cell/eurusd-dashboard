from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from models.candle import Candle
from services import kz_magnet_strategy as magnet


START = datetime(2026, 12, 4, 16, tzinfo=timezone.utc)
QUARTER = timedelta(minutes=15)


def bar(t, o, h, l, c, v=100):
    return Candle(time=t, open=o, high=h, low=l, close=c, volume=v)


def test_december_4_telegram_breakout():
    # Public dashboard M15 bars from 13:00 to 16:15 UTC, saved after the alert.
    prices = [
        (3649.33, 3650.93, 3631.12, 3633.125, 12682),
        (3633.075, 3640.565, 3632.61, 3639.245, 9862),
        (3639.195, 3713.72, 3638.13, 3710.06, 45801),
        (3710.07, 3715.245, 3699.355, 3708.21, 37095),
        (3708.195, 3731.38, 3706.355, 3725.56, 30755),
        (3725.595, 3726.165, 3706.955, 3716.405, 20205),
        (3716.51, 3735.545, 3716.135, 3726.98, 29265),
        (3727.04, 3734.945, 3722.1, 3725.44, 26575),
        (3725.39, 3729.005, 3717.335, 3722.435, 22895),
        (3722.41, 3728.145, 3712.2, 3717.75, 25203),
        (3717.72, 3733.5, 3717.235, 3730.555, 19025),
        (3730.475, 3741.655, 3729.855, 3732.9, 15765),
        (3732.905, 3756.275, 3732.71, 3754.965, 17692),
    ]
    candles = [bar(START + (i-12)*QUARTER, *prices_) for i, prices_ in enumerate(prices)]
    from services.volume_pivot_flux import compute_vppp_flux
    profile = compute_vppp_flux(candles[:-1])
    assert (profile.session_high, profile.poc) == (3741.66, 3721.35)
    assert round(profile.session_high + 0.15 * 20, 2) == 3744.66
    for atr in (20.0, 24.47):
        assert magnet.detect_kz_magnet(candles, START + timedelta(minutes=22), atr) is None


@pytest.fixture
def prior(monkeypatch):
    from services import volume_pivot_flux
    profile = SimpleNamespace(r1=103, s1=97, session_high=112, session_low=88,
                              poc=100, pp=100, flux_bias=0, flux_label="neutral")
    monkeypatch.setattr(volume_pivot_flux, "compute_vppp_flux", lambda bars: profile)
    return [bar(START - (12-i)*QUARTER, 99, 112, 88, 100) for i in range(12)]


@pytest.mark.parametrize("direction", ["BUY", "SELL"])
def test_reentry_anchors_to_observed_sweep_in_both_directions(prior, direction):
    if direction == "SELL":
        outside = bar(START, 111, 115, 109, 114)
        reclaim = bar(START + QUARTER, 114, 116, 108, 110)
        expected = (110, 117.5, "rejection high")
    else:
        outside = bar(START, 89, 91, 85, 86)
        reclaim = bar(START + QUARTER, 86, 92, 84, 90)
        expected = (90, 82.5, "rejection low")
    candles = [*prior, outside, reclaim]
    assert magnet.detect_kz_magnet(candles, START + QUARTER, 10) is None
    setup = magnet.detect_kz_magnet(candles, START + 2*QUARTER, 10)
    assert (setup.entry, setup.sl, setup.stop_reference) == expected
    assert (setup.direction, setup.risk_pts, setup.tp1, setup.rr_tp1) == (direction, 7.5, 100, 1.33)
    assert setup.tp2 is None  # VWAP and POC coincide.
    assert setup.trigger_time == START + 2*QUARTER


def test_untouched_range_and_session_evidence(prior):
    inside = bar(START, 109, 111, 108, 110)
    now = START + QUARTER
    setup = magnet.detect_kz_magnet([*prior, inside], now, 10)
    assert (setup.sl, setup.stop_reference, setup.stop_reference_price) == (113.5, "prior session high", 112)
    assert magnet.detect_kz_magnet([*prior, inside], now - timedelta(seconds=1), 10) is None
    assert magnet.detect_kz_magnet([*prior, inside], now + QUARTER, 10) is None
    assert magnet.detect_kz_magnet([*prior[:-1], inside], now, 10) is None
    assert magnet.detect_kz_magnet([*prior, bar(START, 109, 111, 100, 110)], now, 10) is None
    assert magnet.detect_kz_magnet([*prior, bar(START, 109, 125, 108, 110)], now, 10) is None
    assert magnet.detect_kz_magnet([*prior, inside], now, float("nan")) is None


def test_live_preview_and_telegram_use_identical_inputs(prior, monkeypatch):
    from config import settings
    from data import candles
    from routers import kz_magnet as dashboard
    from services import background_scheduler, strategist_runner as runner

    now = START + QUARTER
    hours = [bar(START - timedelta(hours=i), 100, 105, 95, 100) for i in range(15, 0, -1)]
    # The still-forming H1 would distort volatility if included.
    hours.append(bar(START, 100, 900, 1, 105))
    minutes = [*prior, bar(START, 109, 111, 108, 110)]
    def feed(interval, **kwargs):
        return SimpleNamespace(source="tradingview", candles=hours if interval == "H1" else minutes)
    monkeypatch.setattr(candles, "get_candles", feed)
    monkeypatch.setattr(magnet, "scan_for_magnet", partial(magnet.scan_for_magnet, now=now))
    verdict = {"macro_context": {"news_risk": "CLEAR"}, "execution_status": "STAND_ASIDE"}
    monkeypatch.setattr(background_scheduler, "get_last_strategist_verdict", lambda: verdict)
    monkeypatch.setattr(runner, "is_weekend_quiet_hours", lambda: False)
    monkeypatch.setattr(settings, "kz_magnet_enabled", True)
    monkeypatch.setattr(settings, "kz_magnet_telegram_alerts", True)
    monkeypatch.setattr(runner, "_last_kz_magnet_alert", {"direction": None, "sent_at": 0, "prior_kz": None})
    send = Mock()
    monkeypatch.setattr(runner, "_send_plain", send)

    preview = dashboard.get_current_setup().data
    assert (preview["atr_h1"], preview["setup"]["sl"]) == (10, 113.5)
    runner._maybe_fire_kz_magnet_alert(None, verdict)
    send.assert_called_once()
    message = send.call_args.args[0]
    assert "KZ MAGNET WATCH" in message and "$113.50" in message and "16:15 UTC" in message
    for news in ("ELEVATED", None):
        verdict["macro_context"]["news_risk"] = news
        assert dashboard.get_current_setup().data["setup"] is None
    hours.pop(-2)  # most recent completed hour is missing
    verdict["macro_context"]["news_risk"] = "CLEAR"
    assert dashboard.get_current_setup().data == {"atr_h1": None, "setup": None}
