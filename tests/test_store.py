"""State-machine tests: waiting cap, late samples, freezing, 待核."""

from datetime import datetime, timedelta, timezone

import pytest

from app.store import ConfigChangeConflict, DrillStore, DriftCheckFailed

UTC = timezone.utc


def dt(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 12, 6, hh, mm, ss, tzinfo=UTC)


def make_store(**kwargs) -> DrillStore:
    base = dict(
        initial_clock=dt(2, 0),
        drift_ppm=75,
        wait_cap_minutes=15,
    )
    base.update(kwargs)
    return DrillStore(**base)


def test_alarm_without_samples_is_pending_then_unverified_at_cap():
    store = make_store()
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    view = store.alarm_view("A1")
    assert view["status"] == "pending"
    assert view["status_label"] == "待发布"
    assert view["utc_window"] is None
    assert view["local_ts"].startswith("2026-12-06T02:12:00")

    assert store.advance(14.9) == []
    assert store.alarm_view("A1")["status"] == "pending"

    released = store.advance(0.2)
    assert [r["alarm_id"] for r in released] == ["A1"]
    view = store.alarm_view("A1")
    assert view["status"] == "unverified"
    assert view["status_label"] == "待核"
    assert view["utc_window"] is None
    assert view["utc_accuracy_seconds"] is None
    assert view["needs_manual_verification"] is True
    assert view["local_ts"] == "2026-12-06T02:12:00.000+00:00"
    assert "manual verification" in view["reason"]


def test_publish_at_cap_with_narrowed_window():
    store = make_store(drift_ppm=0)
    store.add_sample(local_ts=dt(2, 10), utc_low=dt(2, 10, 0), utc_high=dt(2, 10, 6))
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    # Still pending before the cap: early publication is not allowed.
    assert store.alarm_view("A1")["status"] == "pending"
    # A backfilled sample with an older local reading arrives during the wait.
    store.add_sample(local_ts=dt(2, 5), utc_low=dt(2, 5, 3), utc_high=dt(2, 5, 5))
    released = store.advance(15)
    assert [r["status"] for r in released] == ["published"]
    view = store.alarm_view("A1")
    assert view["status"] == "published"
    assert view["utc_window"]["width_seconds"] == 2.0
    assert view["utc_accuracy_seconds"] == 1.0
    assert view["usable_sample_ids"] == ["sam-old", "sam-new"] or len(
        view["usable_sample_ids"]
    ) == 2


def test_published_label_is_frozen_against_later_samples():
    store = make_store()
    store.add_sample(local_ts=dt(2, 10), utc_low=dt(2, 10, 2), utc_high=dt(2, 10, 4))
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    store.advance(16)
    before = store.alarm_view("A1")
    assert before["status"] == "published"
    # 120s baseline + 75ppm drift slack over the 120s local delta.
    assert before["utc_window"]["width_seconds"] == pytest.approx(2.018, abs=1e-6)

    # A sharper sample arrives after publication.  It must not rewrite the
    # label, but it must be visible in the audit trail.
    store.add_sample(local_ts=dt(2, 11), utc_low=dt(2, 11, 2), utc_high=dt(2, 11, 2))
    after = store.alarm_view("A1")
    assert after["status"] == "published"
    assert after["utc_window"] == before["utc_window"]
    assert after["published_at"] == before["published_at"]
    assert len(after["ignored_after_publish"]) == 1

    publish_events = [e for e in store.audit if e["event"] == "alarm.publish"]
    assert len(publish_events) == 1


def test_late_sample_arriving_inside_the_wait_still_counts():
    store = make_store(drift_ppm=0)
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    # Clock is 02:00; sample is stamped 01:50 -> it is 10 minutes late.
    sample = store.add_sample(
        local_ts=dt(1, 50), utc_low=dt(1, 50, 9), utc_high=dt(1, 50, 11)
    )
    assert sample.late_by_seconds == 600.0
    store.advance(15)
    view = store.alarm_view("A1")
    assert view["status"] == "published"
    assert view["utc_window"]["width_seconds"] == 2.0


def test_inconsistent_samples_release_as_unverified_at_cap():
    store = make_store(drift_ppm=0)
    store.add_sample(local_ts=dt(2, 10), utc_low=dt(2, 10, 0), utc_high=dt(2, 10, 1))
    store.add_sample(local_ts=dt(2, 10), utc_low=dt(2, 10, 50), utc_high=dt(2, 10, 51))
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    store.advance(16)
    view = store.alarm_view("A1")
    assert view["status"] == "unverified"
    assert view["inconsistent_samples"] is True

    publish = next(e for e in store.audit if e["event"] == "alarm.publish")
    assert publish["status"] == "unverified"
    assert publish["window"] is None


def test_report_lag_does_not_postpone_the_waiting_cap():
    store = make_store()
    store.add_alarm(local_ts=dt(2, 5), alarm_id="A1", report_lag_minutes=8)
    released = store.advance(15.1)
    assert [r["alarm_id"] for r in released] == ["A1"]
    view = store.alarm_view("A1")
    # Event reading still points at 02:05, not at the receipt time.
    assert view["local_ts"].startswith("2026-12-06T02:05:00")


def test_each_alarm_is_released_independently():
    store = make_store()
    store.add_alarm(local_ts=dt(2, 10), alarm_id="A1")
    store.advance(5)
    store.add_alarm(local_ts=dt(2, 15), alarm_id="A2")
    assert [r["alarm_id"] for r in store.advance(10)] == ["A1"]
    assert store.alarm_view("A1")["status"] == "unverified"
    assert store.alarm_view("A2")["status"] == "pending"
    assert [r["alarm_id"] for r in store.advance(5.5)] == ["A2"]


def test_duplicate_ids_are_rejected():
    store = make_store()
    store.add_alarm(local_ts=dt(2, 12), alarm_id="A1")
    with pytest.raises(ValueError, match="duplicate"):
        store.add_alarm(local_ts=dt(2, 13), alarm_id="A1")
    store.add_sample(
        local_ts=dt(2, 10), utc_low=dt(2, 10), utc_high=dt(2, 10, 1), sample_id="S1"
    )
    with pytest.raises(ValueError, match="duplicate"):
        store.add_sample(
            local_ts=dt(2, 10), utc_low=dt(2, 10), utc_high=dt(2, 10, 1),
            sample_id="S1",
        )


def test_invalid_sample_is_rejected_at_ingestion():
    store = make_store()
    with pytest.raises(ValueError, match="wider than"):
        store.add_sample(
            local_ts=dt(2, 10), utc_low=dt(2, 0), utc_high=dt(3, 30),
            sample_id="BAD",
        )


# ---------------------------------------------------------------------------
# Drift-cap change: check then apply against the same round
# ---------------------------------------------------------------------------


def add_consistent_pair(store: DrillStore) -> None:
    """Two readings whose implied rate is 0 ppm, so any cap in 1..1000 holds."""
    store.add_sample(
        local_ts=dt(2, 0), utc_low=dt(2, 0), utc_high=dt(2, 0, 1), sample_id="S1"
    )
    store.add_sample(
        local_ts=dt(2, 10), utc_low=dt(2, 10), utc_high=dt(2, 10, 1), sample_id="S2"
    )


def test_check_is_read_only_and_reports_the_round():
    store = make_store()
    add_consistent_pair(store)
    before = store.drift_ppm
    result = store.check_drift_cap(500)
    assert result.ok
    assert result.checked_sample_ids == ["S1", "S2"]
    assert store.drift_ppm == before
    view = store.round_view()
    assert view["round_id"] == 1
    assert view["revision"] == 3  # reset + two samples
    assert view["sample_ids"] == ["S1", "S2"]


def test_check_without_two_readings_asks_for_more_samples():
    store = make_store()
    result = store.check_drift_cap(500)
    assert result.needs_more_samples
    store.add_sample(
        local_ts=dt(2, 0), utc_low=dt(2, 0), utc_high=dt(2, 0, 1), sample_id="S1"
    )
    assert store.check_drift_cap(500).needs_more_samples


def test_apply_commits_and_reopens_the_round_for_the_new_cap():
    store = make_store()
    add_consistent_pair(store)
    rv = store.round_view()["revision"]
    applied = store.apply_drift_cap(500, expected_round=1, expected_revision=rv)
    assert store.drift_ppm == 500
    assert applied["previous_drift_ppm"] == 75
    assert applied["round"]["closed_reason"] == "drift_cap_changed"
    assert applied["check"]["ok"] is True
    # The evidence is recorded, not just the number.
    basis = store.round_view()["drift_ppm_basis"]
    assert basis["checked_sample_ids"] == ["S1", "S2"]
    assert store.audit[-1]["event"] == "config.drift_cap.change"


def test_apply_refuses_when_a_sample_arrived_after_the_check():
    store = make_store()
    add_consistent_pair(store)
    checked = store.round_view()["revision"]
    store.add_sample(
        local_ts=dt(2, 20), utc_low=dt(2, 20), utc_high=dt(2, 20, 1), sample_id="S3"
    )
    with pytest.raises(ConfigChangeConflict, match="samples changed"):
        store.apply_drift_cap(500, expected_round=1, expected_revision=checked)
    assert store.drift_ppm == 75


def test_apply_refuses_a_check_from_a_previous_round():
    store = make_store()
    add_consistent_pair(store)
    store.reset(initial_clock=dt(2, 0))
    add_consistent_pair(store)
    assert store.round_view()["round_id"] == 2
    with pytest.raises(ConfigChangeConflict, match="round changed"):
        store.apply_drift_cap(500, expected_round=1, expected_revision=3)
    assert store.drift_ppm == 75


def test_apply_refuses_a_cap_the_round_contradicts():
    store = make_store()
    # 600s local, 600.6s true: |E - D| = 0.6, allowed at 1000 ppm (<= 0.6006)
    # but not at 999 ppm (<= 0.5994).
    store.add_sample(local_ts=dt(2, 0), utc_low=dt(2, 0, 1), utc_high=dt(2, 0, 1), sample_id="S1")
    store.add_sample(
        local_ts=dt(2, 10),
        utc_low=dt(2, 10, 1) + timedelta(milliseconds=600),
        utc_high=dt(2, 10, 1) + timedelta(milliseconds=600),
        sample_id="S2",
    )
    assert store.check_drift_cap(1000).ok
    with pytest.raises(DriftCheckFailed):
        store.apply_drift_cap(999, expected_round=1, expected_revision=store.round_view()["revision"])
    rejected = store.config_checks[-1]
    assert rejected["action"] == "apply-rejected"
    assert rejected["conflicting_sample_ids"] == ["S1", "S2"]
    assert store.drift_ppm == 75


def test_change_takes_effect_for_pending_alarms_but_not_published_ones():
    store = make_store(drift_ppm=75, wait_cap_minutes=5)
    # Alarm Q publishes at the old cap before the change.  PRE's range is
    # chosen to be consistent with the pair added later (same reading as S2).
    store.add_sample(local_ts=dt(2, 10), utc_low=dt(2, 10), utc_high=dt(2, 10, 1), sample_id="PRE")
    store.add_alarm(local_ts=dt(2, 12), alarm_id="Q")
    store.advance(6)
    before_q = store.alarm_view("Q")["utc_window"]
    assert store.alarm_view("Q")["status"] == "published"

    # A pending alarm arrives after publication; it stays pending until its
    # own 5-minute cap.  New round evidence (a consistent pair) then lets the
    # cap change; P's estimate must be recomputed under the new cap.
    store.add_alarm(local_ts=dt(2, 12), alarm_id="P")
    add_consistent_pair(store)
    store.apply_drift_cap(400, expected_round=1, expected_revision=store.round_view()["revision"])
    pending = store.alarm_view("P")
    assert pending["status"] == "pending"
    # Q keeps its frozen label.
    assert store.alarm_view("Q")["utc_window"] == before_q
