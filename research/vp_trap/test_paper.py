"""Regression cases for the paired experiment. Run with PYTHONPATH=backend."""
from dataclasses import replace
from datetime import timedelta

import pytest

from paper import Bar, H1, M15, Series, Watch, enter, price_retest, quote_limit, replay, summarize, unique_watches, utc

T = utc("2026-01-12T12:00:00Z")
BUY = Watch("1", T, "BUY", "VAL", 71, 100, 95, 110, 120, 130)
SELL = replace(BUY, id="2", side="SELL", setup="VAH", stop=105, tp1=90, tp2=80, tp3=70)


def bar(t, o=100, h=101, l=99, c=100):
    return Bar(t, o, h, l, c, 10)


def prices(overrides=None, step=M15):
    bars = {T + i * step: bar(T + i * step) for i in range(timedelta(hours=10) // step)}
    bars.update(overrides or {})
    return Series(bars.values(), step)


def hours():
    return Series([bar(T - i * H1) for i in range(1, 9)], H1)


@pytest.mark.parametrize("w,entry,loss,win", [(BUY, 102, 95, 110), (SELL, 98, 105, 90)])
def test_cost_and_same_bar_stop_first(w, entry, loss, win):
    b = bar(T + M15, h=max(loss, win) + 1, l=min(loss, win) - 1)
    a = enter(w, T, prices({b.time: b}), 2, False)
    assert (a.status, a.entry, a.exit_price, a.net_r, a.ambiguous) == ("STOP", entry, loss, -1, True)


def test_opening_gap_takes_priority_and_stop_can_lose_more_than_one_r():
    t = T + M15
    win = enter(BUY, T, prices({t: bar(t, 112, 113, 94, 98)}), 2, False)
    loss = enter(BUY, T, prices({t: bar(t, 92, 115, 90, 95)}), 2, False)
    assert (win.status, win.exit_price, win.ambiguous) == ("TP1", 110, False)
    assert loss.exit_price == 92 and loss.net_r < -1


def test_past_or_incomplete_paths_do_not_count_as_losses():
    d = Series([bar(T)], M15)
    assert enter(BUY, T, d, 2, False).status == "UNRESOLVED"
    assert not d.covers(T, T + 3 * M15)
    censored = replay(replace(BUY, time=T + timedelta(minutes=5)),
                      prices({T: bar(T, l=94)}), hours())
    assert {r.status for r in censored.values()} == {"UNRESOLVED"}
    a = enter(BUY, T, prices(), 2, False)
    assert a.status == "TIMEOUT" and a.net_r == pytest.approx(-2 / 7)


def test_hourly_confirm_uses_only_closed_bars_and_reprices_at_next_open():
    w = replace(BUY, time=T + timedelta(seconds=1), tp1=125, tp2=135, tp3=145)
    # An unclosed candle at 13:00 would imply the opposite direction.
    hs = Series(hours().bars + [bar(T, 100, 106, 99.5, 105), bar(T + H1, 88, 90, 80, 81)], H1)
    quote = bar(T + H1, 104, 105, 102, 103)
    winner = bar(T + H1 + M15, 103, 126, 102, 123)
    a = replay(w, prices({quote.time: quote, winner.time: winner}), hs)["hourly_and_room"]
    assert a.entry_time == T + H1 and a.entry == 106 and a.status == "TP1"
    # Crossing TP1 before confirmation cancels the watch.
    early = bar(T + 2*M15, 100, 126, 99, 123)
    assert replay(w, prices({early.time: early}), hs)["hourly_and_room"].status == "SKIP"


def test_price_retest_expires_and_checks_intervening_minutes():
    w = replace(BUY, tp1=106, tp2=112)
    assert quote_limit(w, 2) == pytest.approx(98.5)
    t = T + M15
    improvement = bar(t, 98, 99, 97, 98)
    winner = bar(t + M15, 100, 107, 99, 103)
    a = price_retest(w, T, prices({t: improvement, winner.time: winner}), 2)
    assert (a.status, a.entry_time, a.entry) == ("TP1", t, 100)
    assert price_retest(w, T, prices(), 2).reason == "price limit expired"
    m1 = timedelta(minutes=1)
    crossed = bar(T + 4 * m1, 100, 101, 94, 99)
    a = price_retest(w, T, prices({t: improvement, crossed.time: crossed}, m1), 2)
    assert a.status == "SKIP" and "bracket" in a.reason


def test_deduplication_and_invalid_old_sell():
    clone = replace(BUY, id="3", time=T + timedelta(seconds=1), setup="PDL")
    assert unique_watches([clone, SELL, BUY]) == [SELL, BUY]
    assert quote_limit(SELL, 2) == pytest.approx(99.5)
    result = replay(replace(SELL, tp1=101), prices(), hours())
    assert all(r.status == "INVALID" for r in result.values())


def test_filtered_winner_costs_an_opportunity_and_empty_has_no_win_rate():
    w = replace(BUY, tp1=103, tp2=115)
    target = bar(T + M15, 101, 104, 99, 103)
    data = summarize([(w, replay(w, prices({target.time: target}), hours()))])
    assert data["paired"] == 1 and data["arms"]["baseline"]["tp1"] == 1
    challenger = data["arms"]["room_only"]
    assert challenger["tp1_rate_pct"] is None
    assert challenger["net_r_per_opportunity"] == 0 and challenger["missed_baseline_tp1"] == 1
