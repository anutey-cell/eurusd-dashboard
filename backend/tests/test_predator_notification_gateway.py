"""
Tests for the Predator Notification Gateway (P233).

Covers all 12 required cases from the notification-architecture spec plus
the acceptance-criterion regression fixture reproducing the user's real
noise pattern (14 events across a morning session, zero Telegrams expected
until an actionable FIRE qualifies).
"""
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Optional
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
import db_models  # noqa: F401  ensure model classes register with Base metadata
from db_models import PredatorSetup, PredatorNotificationEvent
from services import predator_setup_registry as registry
from services import predator_notification_gateway as gateway


# ─────────────────────────────────────────────────────────────────────────────
# Test scaffolding
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    s = SessionLocal()
    yield s
    s.close()


class FakeSettings:
    def __init__(self, mode="gateway", min_rr=1.2, bucket=5.0, max_bar_age=15,
                 telegram_enabled=True):
        self.predator_telegram_enabled = telegram_enabled
        self.predator_notification_architecture = mode
        self.predator_notification_mode = "ACTIONABLE_ONLY"
        self.predator_notification_min_rr = min_rr
        self.predator_setup_price_bucket = bucket
        self.predator_notification_max_bar_age_min = max_bar_age


@dataclass
class FakeSignal:
    """Minimal predator signal for gateway tests."""
    state: str
    archetype: str = "PDL_BREAK"
    direction: str = "SELL"
    entry: float = 4430.0
    stop_loss: float = 4438.0
    tp1: float = 4410.0
    tp2: float = 4390.0
    rr: float = 2.5
    confidence: str = "HIGH"
    bar_time: Optional[datetime] = None
    overextended: bool = False

    def __post_init__(self):
        if self.bar_time is None:
            self.bar_time = datetime.now(timezone.utc)


def _msg_builder(sig, setup):
    return f"FIRE {setup.setup_id} entry={sig.entry:.2f}"


def _inv_builder(setup, reason):
    return f"INVALIDATED {setup.setup_id} — {reason}"


# ─────────────────────────────────────────────────────────────────────────────
# Must NOT send
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", ["legacy", "shadow", "gateway"])
def test_muted_predator_only_records_shadow_decisions(db, mode):
    settings = FakeSettings(mode=mode, telegram_enabled=False)
    builder = Mock()
    with patch.object(gateway, "_send_via_telegram") as send:
        fire = gateway.route_signal(db, FakeSignal(state="FIRE"), key_level=4430.0,
                                    message_builder=builder, settings=settings)
        setup = db.query(PredatorSetup).one()
        assert fire["would_send"] and not fire["sent"]
        assert setup.notification_state == "NOT_SENT"
        assert setup.shadow_notification_state == "ACTIONABLE_SENT"

        # A setup delivered before the mute must also stop sending lifecycle alerts.
        setup.notification_state = "ACTIONABLE_SENT"
        invalidation = gateway.route_invalidation(
            db, setup_id=setup.setup_id, reason_text="expired",
            message_builder=builder, settings=settings,
        )
        assert not invalidation["sent"]
        assert setup.notification_state == "ACTIONABLE_SENT"
        assert setup.shadow_notification_state == "INVALIDATED_SENT"
        builder.assert_not_called()
        send.assert_not_called()
    events = db.query(PredatorNotificationEvent).order_by(PredatorNotificationEvent.id)
    assert [(e.architecture_mode, e.decision) for e in events] == [
        ("shadow", "WOULD_SEND"), ("shadow", "WOULD_SEND"),
    ]


def test_muted_scheduler_persists_watch_and_expiry_without_legacy_telegram(db, monkeypatch):
    import database
    from config import settings
    from services import background_scheduler as scheduler, predator_engine, strategist_runner

    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db.bind, autoflush=False))
    monkeypatch.setattr(settings, "predator_telegram_enabled", False)
    monkeypatch.setattr(settings, "predator_notification_architecture", "shadow")
    monkeypatch.setattr(scheduler, "_PREDATOR_SEEN", {})
    monkeypatch.setattr(scheduler, "_PREDATOR_ARMED_TRACKING", {})
    monkeypatch.setattr(scheduler, "_PREDATOR_ARMED_TELEGRAM_LAST", {})
    monkeypatch.setattr(scheduler, "_PREDATOR_ARMED_STALE_S", 0)
    signal = FakeSignal(state="ARMED", archetype="APPROACHING_LEVEL")
    signal.fingerprint = "armed-bar"
    monkeypatch.setattr(predator_engine, "evaluate", Mock(side_effect=[[signal], []]))
    monkeypatch.setattr(predator_engine, "format_telegram_alert", Mock(return_value="armed"))
    monkeypatch.setattr(predator_engine, "format_telegram_invalidated", Mock(return_value="expired"))
    with (
        patch.object(strategist_runner, "_send_plain") as legacy_send,
        patch.object(gateway, "_send_via_telegram") as gateway_send,
    ):
        scheduler._run_predator_iteration()
        # An alert queued for expiry may have been announced before the mute.
        key, = scheduler._PREDATOR_ARMED_TRACKING
        scheduler._PREDATOR_ARMED_TELEGRAM_LAST[key] = 1
        scheduler._run_predator_iteration()
        legacy_send.assert_not_called()
        gateway_send.assert_not_called()
    assert db.query(PredatorSetup).one().internal_state == "INVALIDATED"
    events = db.query(PredatorNotificationEvent).order_by(PredatorNotificationEvent.id)
    assert [(e.msg_type, e.decision) for e in events] == [
        ("ACTIONABLE", "WOULD_SUPPRESS"), ("INVALIDATION", "WOULD_SUPPRESS"),
    ]


def test_1_approaching_level_no_send(db):
    """ARMED signal → gateway must not send."""
    sig = FakeSignal(state="ARMED", archetype="APPROACHING_LEVEL")
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r = gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings())
        mock.assert_not_called()
    assert r["sent"] is False
    assert r["reason"] == "not_actionable"


def test_2_repeated_proximity_same_bucket(db):
    """10 ARMED evaluations at same bucket → 1 setup row, 0 sends."""
    sig = FakeSignal(state="ARMED", archetype="APPROACHING_LEVEL", entry=4430.0)
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        for _ in range(10):
            gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings())
        mock.assert_not_called()
    setups = db.query(PredatorSetup).all()
    assert len(setups) == 1
    assert setups[0].observation_count == 10


def test_3_developing_asian_low_shifts(db):
    """Level shifts within one 5pt bucket → still one setup, 0 sends."""
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        for shift in (0.0, 0.5, 1.2, -0.8, 2.1):
            level = 4430.0 + shift
            sig = FakeSignal(state="ARMED", archetype="ASIAN_BREAKDOWN",
                              entry=level)
            gateway.route_signal(db, sig, key_level=level,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings())
        mock.assert_not_called()
    assert db.query(PredatorSetup).count() == 1


def test_4_candidate_invalidated_never_actionable(db):
    """ARMED then invalidated with no prior FIRE Telegram → silent."""
    sig = FakeSignal(state="ARMED", archetype="ASIAN_BREAKDOWN")
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        gateway.route_signal(db, sig, key_level=4430.0,
                              message_builder=_msg_builder,
                              settings=FakeSettings())
        setup_id = registry.setup_id_for(direction="SELL",
                                          archetype="ASIAN_BREAKDOWN",
                                          key_level=4430.0)
        r = gateway.route_invalidation(db, setup_id=setup_id,
                                        reason_text="test",
                                        message_builder=_inv_builder,
                                        settings=FakeSettings())
        mock.assert_not_called()
    assert r["sent"] is False
    assert r["reason"] == "never_actionable_invalidation"


def test_5_restart_preserves_notification_state(db):
    """Simulate restart by re-instantiating a session against the same DB;
    setup + notification_state must persist and prevent resend (gateway mode)."""
    engine = db.bind
    from sqlalchemy.orm import sessionmaker
    SessionLocal = sessionmaker(bind=engine)

    # Session A — send one actionable
    sess_a = SessionLocal()
    sig = FakeSignal(state="FIRE")
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        gateway.route_signal(sess_a, sig, key_level=4430.0,
                              message_builder=_msg_builder,
                              settings=FakeSettings())
        assert mock.call_count == 1
    sess_a.commit()
    sess_a.close()

    # Session B (post-restart) — same signal must NOT resend
    sess_b = SessionLocal()
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r = gateway.route_signal(sess_b, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings())
        mock.assert_not_called()
    assert r["reason"] == "duplicate_setup"


def test_shadow_never_advances_real_notification_state(db):
    """Shadow mode must NEVER touch the real notification_state column."""
    sig = FakeSignal(state="FIRE")
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r = gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings(mode="shadow"))
        mock.assert_not_called()
    assert r["would_send"] is True
    setup = db.query(PredatorSetup).one()
    assert setup.notification_state == "NOT_SENT"           # untouched
    assert setup.shadow_notification_state == "ACTIONABLE_SENT"


def test_shadow_duplicate_uses_shadow_state_not_real_state(db):
    """Second FIRE in shadow reports duplicate_setup off shadow state."""
    sig = FakeSignal(state="FIRE")
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")):
        r1 = gateway.route_signal(db, sig, key_level=4430.0,
                                    message_builder=_msg_builder,
                                    settings=FakeSettings(mode="shadow"))
        r2 = gateway.route_signal(db, sig, key_level=4432.0,
                                    message_builder=_msg_builder,
                                    settings=FakeSettings(mode="shadow"))
    assert r1["would_send"] is True
    assert r2["would_send"] is False
    assert r2["reason"] == "duplicate_setup"
    setup = db.query(PredatorSetup).one()
    assert setup.notification_state == "NOT_SENT"           # still untouched


def test_cutover_shadow_only_setup_is_treated_as_unsent_by_gateway(db):
    """
    ACCEPTANCE — the user-specified cutover regression.
    Setup A observed as FIRE while mode=SHADOW → WOULD_SEND recorded.
    Same setup observed again in SHADOW → WOULD_SUPPRESS duplicate_setup.
    Mode flips to GATEWAY.
    Same setup observed again → gateway SENDS (real notification_state was
    never touched by shadow, so the first real actionable qualification
    post-cutover is genuinely new to the user).
    """
    sig = FakeSignal(state="FIRE", entry=4430.0)

    # 1. FIRE while mode=SHADOW
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r1 = gateway.route_signal(db, sig, key_level=4430.0,
                                    message_builder=_msg_builder,
                                    settings=FakeSettings(mode="shadow"))
        mock.assert_not_called()
    assert r1["would_send"] is True
    assert r1["sent"] is False

    setup = db.query(PredatorSetup).one()
    assert setup.notification_state == "NOT_SENT"
    assert setup.shadow_notification_state == "ACTIONABLE_SENT"

    # 2. Same FIRE again in shadow → duplicate
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r2 = gateway.route_signal(db, sig, key_level=4431.0,
                                    message_builder=_msg_builder,
                                    settings=FakeSettings(mode="shadow"))
        mock.assert_not_called()
    assert r2["would_send"] is False
    assert r2["reason"] == "duplicate_setup"

    # 3. FLIP mode to gateway. Real state still NOT_SENT.
    setup = db.query(PredatorSetup).one()
    assert setup.notification_state == "NOT_SENT", \
        "shadow observations must NOT have advanced real state"

    # 4. Same FIRE now qualifies under real gateway — must SEND
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r3 = gateway.route_signal(db, sig, key_level=4430.5,
                                    message_builder=_msg_builder,
                                    settings=FakeSettings(mode="gateway"))
        mock.assert_called_once()
    assert r3["sent"] is True

    # 5. Real state advances now — first time
    setup = db.query(PredatorSetup).one()
    assert setup.notification_state == "ACTIONABLE_SENT"

    # 6. Same setup again in gateway → real duplicate now
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r4 = gateway.route_signal(db, sig, key_level=4431.0,
                                    message_builder=_msg_builder,
                                    settings=FakeSettings(mode="gateway"))
        mock.assert_not_called()
    assert r4["reason"] == "duplicate_setup"


def test_6_minor_confidence_shift_no_send(db):
    """Confidence changes on an ARMED signal must not create new sends."""
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        for conf in ("MED", "HIGH", "MED", "HIGH", "MED"):
            sig = FakeSignal(state="ARMED", archetype="APPROACHING_LEVEL",
                              confidence=conf)
            gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings())
        mock.assert_not_called()
    setups = db.query(PredatorSetup).all()
    assert len(setups) == 1
    assert setups[0].observation_count == 5


def test_7_M5_recalc_same_hypothesis(db):
    """12 M5 evaluations on same hypothesis → 1 setup, 0 sends."""
    now = datetime.now(timezone.utc)
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        for i in range(12):
            sig = FakeSignal(state="ARMED", archetype="PDL_BREAK",
                              bar_time=now - timedelta(minutes=i * 5))
            gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings())
        mock.assert_not_called()
    assert db.query(PredatorSetup).count() == 1


# ─────────────────────────────────────────────────────────────────────────────
# Must send
# ─────────────────────────────────────────────────────────────────────────────

def test_8_first_qualified_fire_sends(db):
    sig = FakeSignal(state="FIRE")
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r = gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings())
        mock.assert_called_once()
    assert r["sent"] is True
    setup = db.query(PredatorSetup).one()
    assert setup.notification_state == "ACTIONABLE_SENT"


def test_9_invalidation_after_actionable_sends(db):
    """FIRE sent → INVALIDATION delivered."""
    sig = FakeSignal(state="FIRE")
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        gateway.route_signal(db, sig, key_level=4430.0,
                              message_builder=_msg_builder,
                              settings=FakeSettings())
        setup_id = db.query(PredatorSetup).one().setup_id
        r = gateway.route_invalidation(db, setup_id=setup_id,
                                        reason_text="stop hit",
                                        message_builder=_inv_builder,
                                        settings=FakeSettings())
        assert mock.call_count == 2
    assert r["sent"] is True
    assert db.query(PredatorSetup).one().notification_state == "INVALIDATED_SENT"


def test_10_no_entry_no_send(db):
    sig = FakeSignal(state="FIRE", entry=0.0)
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r = gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings())
        mock.assert_not_called()
    assert r["reason"] == "no_entry"


def test_11_rr_below_min_no_send(db):
    sig = FakeSignal(state="FIRE", rr=0.5)
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r = gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings(min_rr=1.2))
        mock.assert_not_called()
    assert r["reason"] == "rr_below_min"


def test_12_stale_bar_no_send(db):
    old_bar = datetime.now(timezone.utc) - timedelta(minutes=45)
    sig = FakeSignal(state="FIRE", bar_time=old_bar)
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r = gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings(max_bar_age=15))
        mock.assert_not_called()
    assert r["reason"] == "stale_data"


# ─────────────────────────────────────────────────────────────────────────────
# ACCEPTANCE regression — user's real noise pattern
# ─────────────────────────────────────────────────────────────────────────────

def test_acceptance_real_noise_pattern_zero_alerts(db):
    """
    Reproduces the user's actual noisy morning:
      14 candidate observations against the same Asian-low hypothesis,
      including invalidations that had no prior actionable send.
    Expected Telegram messages under new architecture: 0.

    Uses a very generous max_bar_age so wall-clock time relative to the
    fixture's synthetic bar_time doesn't leak into freshness checks.
    """
    base = datetime.now(timezone.utc) - timedelta(minutes=140)
    kl = 4430.0
    # Very generous freshness window so this test isolates ARMED/INVALIDATION
    # architecture behavior only.
    S = FakeSettings(max_bar_age=10_000)
    events = [
        ("ARMED", 0),   ("ARMED", 5),   ("INVALIDATED", 10),
        ("ARMED", 15),  ("INVALIDATED", 15), ("INVALIDATED", 25),
        ("ARMED", 56),  ("ARMED", 61),  ("INVALIDATED", 71),
        ("INVALIDATED", 76), ("ARMED", 100), ("ARMED", 115),
        ("INVALIDATED", 125), ("INVALIDATED", 130),
    ]
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        for kind, off in events:
            when = base + timedelta(minutes=off)
            if kind == "ARMED":
                sig = FakeSignal(state="ARMED", archetype="ASIAN_BREAKDOWN",
                                  bar_time=when)
                gateway.route_signal(db, sig, key_level=kl,
                                      message_builder=_msg_builder,
                                      settings=S)
            else:
                sid = registry.setup_id_for(direction="SELL",
                                             archetype="ASIAN_BREAKDOWN",
                                             key_level=kl, now_utc=when)
                gateway.route_invalidation(db, setup_id=sid,
                                            reason_text="stale window",
                                            message_builder=_inv_builder,
                                            settings=S)
        assert mock.call_count == 0

    # Then one genuinely actionable FIRE with a fresh bar → 1 Telegram
    sig = FakeSignal(state="FIRE", archetype="ASIAN_BREAKDOWN",
                      bar_time=datetime.now(timezone.utc))
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")) as mock:
        r = gateway.route_signal(db, sig, key_level=kl,
                                  message_builder=_msg_builder,
                                  settings=S)
        assert mock.call_count == 1
    assert r["sent"] is True


def test_delivery_failure_does_not_advance_real_state(db):
    """
    A failed Telegram delivery MUST NOT mark notification_state as
    ACTIONABLE_SENT. Setup remains eligible for retry on the next
    observation. This proves the fix for delivery-semantics validation.
    """
    sig = FakeSignal(state="FIRE")
    # Simulate Telegram delivery failure (both recipients failed)
    with patch.object(gateway, "_send_via_telegram",
                       return_value=(False, "primary:HTTP502; secondary:HTTP502")) as mock:
        r = gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings(mode="gateway"))
        mock.assert_called_once()   # send was attempted
    assert r["sent"] is False
    assert r["reason"] == "delivery_failed"
    setup = db.query(PredatorSetup).one()
    assert setup.notification_state == "NOT_SENT", \
        "failed delivery must NOT advance real notification_state"

    # Retry with successful delivery — same setup now sends
    with patch.object(gateway, "_send_via_telegram",
                       return_value=(True, "ok")) as mock:
        r = gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings(mode="gateway"))
        mock.assert_called_once()
    assert r["sent"] is True
    setup = db.query(PredatorSetup).one()
    assert setup.notification_state == "ACTIONABLE_SENT"


def test_metrics_endpoint_counts_correctly(db):
    """notification_metrics reports realistic numbers after a mixed run."""
    with patch.object(gateway, "_send_via_telegram", return_value=(True, "ok")):
        for _ in range(5):
            gateway.route_signal(db, FakeSignal(state="ARMED"),
                                  key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings())
        gateway.route_signal(db, FakeSignal(state="FIRE"),
                              key_level=4500.0,
                              message_builder=_msg_builder,
                              settings=FakeSettings())
    m = gateway.notification_metrics(db, hours=24)
    assert m["telegram_messages_sent"] == 1
    assert m["telegram_messages_suppressed"] >= 5
    assert m["setup_ids_created"] == 2


# ─────────────────────────────────────────────────────────────────────────────
# Delivery policy — PRIMARY_RECIPIENT_SUCCESS
# ─────────────────────────────────────────────────────────────────────────────

class _MockResp:
    def __init__(self, status_code: int):
        self.status_code = status_code
        self.is_success = 200 <= status_code < 300


def _stub_settings(tok1="TOK1", cid1="CID1", tok2="TOK2", cid2="CID2"):
    from services import strategist_runner
    s = strategist_runner.settings
    s.telegram_bot_token = tok1
    s.telegram_chat_id = cid1
    s.telegram_bot_token_2 = tok2
    s.telegram_chat_id_2 = cid2
    return s


def test_deliver_plain_primary_fail_secondary_success_returns_false():
    """
    Primary fails + secondary succeeds under PRIMARY_RECIPIENT_SUCCESS:
      delivered = False, retry-eligible.
    Secondary success must NOT substitute for a failed primary.
    """
    from services import strategist_runner
    _stub_settings()

    def _side_effect(url, **kwargs):
        return _MockResp(500) if "TOK1" in url else _MockResp(200)

    with patch("httpx.post", side_effect=_side_effect):
        delivered, diag = strategist_runner.deliver_plain("hello")
    assert delivered is False
    assert "primary_failed" in diag
    assert "secondary_ok_but_ignored" in diag


def test_deliver_plain_primary_success_secondary_fail_returns_true():
    """
    Primary succeeds + secondary fails under PRIMARY_RECIPIENT_SUCCESS:
      delivered = True (secondary is best-effort).
      Secondary failure is surfaced in the diagnostic but does not
      block advancing notification_state.
    """
    from services import strategist_runner
    _stub_settings()

    def _side_effect(url, **kwargs):
        return _MockResp(200) if "TOK1" in url else _MockResp(500)

    with patch("httpx.post", side_effect=_side_effect):
        delivered, diag = strategist_runner.deliver_plain("hello")
    assert delivered is True
    assert "primary_ok" in diag
    assert "secondary_failed" in diag


def test_deliver_plain_both_ok_returns_true():
    from services import strategist_runner
    _stub_settings()
    with patch("httpx.post", return_value=_MockResp(200)):
        delivered, diag = strategist_runner.deliver_plain("hello")
    assert delivered is True
    assert diag == "ok"


def test_deliver_plain_both_fail_returns_false():
    from services import strategist_runner
    _stub_settings()
    with patch("httpx.post", return_value=_MockResp(500)):
        delivered, diag = strategist_runner.deliver_plain("hello")
    assert delivered is False
    assert "primary_failed" in diag
    assert "secondary_failed" in diag


def test_deliver_plain_no_recipients_returns_false():
    from services import strategist_runner
    _stub_settings(tok1="", cid1="", tok2="", cid2="")
    delivered, diag = strategist_runner.deliver_plain("hello")
    assert delivered is False
    assert diag == "no_recipients_configured"


def test_gateway_state_untouched_when_primary_fails_but_secondary_ok(db):
    """
    Full integration: when deliver_plain reports (False, ...) because primary
    failed even though secondary succeeded, the gateway leaves real
    notification_state = NOT_SENT so the setup remains retry-eligible.
    """
    sig = FakeSignal(state="FIRE")
    with patch.object(gateway, "_send_via_telegram",
                       return_value=(False, "primary_failed:HTTP500;secondary_ok_but_ignored")):
        r = gateway.route_signal(db, sig, key_level=4430.0,
                                  message_builder=_msg_builder,
                                  settings=FakeSettings(mode="gateway"))
    assert r["sent"] is False
    assert r["reason"] == "delivery_failed"
    row = db.query(PredatorSetup).one()
    assert row.notification_state == "NOT_SENT"


def test_legacy_metric_labelled_as_send_attempt_not_delivery(db):
    """
    Legacy instrumentation must be labelled as SEND ATTEMPT, not confirmed
    delivery, since the legacy _send_plain path cannot report HTTP status
    at its call site.
    """
    from services.predator_notification_gateway import record_legacy_send
    record_legacy_send(db, setup_id="TEST_SETUP", msg_type="ACTIONABLE_FIRE",
                        internal_state="FIRE")
    db.commit()
    m = gateway.notification_metrics(db, hours=24)
    assert m["legacy_send_attempts"] == 1
    # Old misleading field name must be gone.
    assert "legacy_messages_actually_sent" not in m
    # Decision label in the underlying event
    row = db.query(PredatorNotificationEvent).filter_by(
        setup_id="TEST_SETUP"
    ).one()
    assert row.decision == "LEGACY_SEND_ATTEMPT"
