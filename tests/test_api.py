"""End-to-end API tests through FastAPI's TestClient (no network needed)."""

from fastapi.testclient import TestClient
import pytest

from app.main import app


@pytest.fixture()
def client():
    c = TestClient(app)
    # Explicit config: a reset keeps whatever drift cap was last applied, and
    # these tests assert on the baseline.
    c.post("/api/demo/reset", json={"drift_ppm": 75})
    yield c
    c.post("/api/demo/reset", json={"drift_ppm": 75})


def test_docs_and_openapi_are_served(client):
    # TestClient follows the "/" -> "/docs" redirect by default.
    assert client.get("/").status_code == 200
    assert client.get("/docs").status_code == 200
    assert client.get("/healthz").json() == {"status": "ok"}
    paths = client.get("/openapi.json").json()["paths"]
    for path in (
        "/api/state",
        "/api/clock/advance",
        "/api/samples",
        "/api/alarms",
        "/api/alarms/{alarm_id}",
        "/api/demo/reset",
    ):
        assert path in paths


def test_source_loss_alarm_is_marked_unverified_at_the_cap(client):
    r = client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:30:00", "alarm_id": "A1"}
    )
    assert r.status_code == 200
    alarm = r.json()["alarm"]
    assert alarm["status"] == "pending"
    assert alarm["status_label"] == "待发布"
    assert alarm["utc_window"] is None

    r = client.post("/api/clock/advance", json={"minutes": 14})
    assert r.json()["released"] == []
    assert client.get("/api/alarms/A1").json()["status"] == "pending"

    r = client.post("/api/clock/advance", json={"minutes": 1})
    assert [a["alarm_id"] for a in r.json()["released"]] == ["A1"]
    alarm = client.get("/api/alarms/A1").json()
    assert alarm["status"] == "unverified"
    assert alarm["status_label"] == "待核"
    assert alarm["utc_window"] is None
    assert alarm["utc_accuracy_seconds"] is None
    # Original local label was preserved verbatim.
    assert alarm["local_ts"].startswith("2026-12-06T10:30:00")
    assert alarm["time_basis"] == "gateway local time only; no usable UTC range"


def test_late_sample_narrows_the_published_window(client):
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    # The clock sits at 10:00 gateway time.  This sample is stamped 10:00
    # exactly but only reaches the collector now and again at 10:40; both
    # are anchored at their own local readings.
    r = client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T09:50:00",
            "utc_low": "2026-12-06T01:50:09Z",
            "utc_high": "2026-12-06T01:50:11Z",
            "sample_id": "NTP-A",
        },
    )
    assert r.status_code == 200
    assert r.json()["sample"]["late_by_seconds"] == 600.0

    client.post("/api/clock/advance", json={"minutes": 15})
    alarm = client.get("/api/alarms/A1").json()
    assert alarm["status"] == "published"
    window = alarm["utc_window"]
    # 10:09..10:11 UTC plus 75ppm drift across a 22-minute local delta.
    assert window["low"].startswith("2026-12-06T02:12:08")
    assert window["high"].startswith("2026-12-06T02:12:11")
    assert alarm["utc_accuracy_seconds"] == pytest.approx(
        window["width_seconds"] / 2.0
    )


def test_backfilled_sample_after_publication_is_ignored_for_the_label(client):
    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T09:50:00",
            "utc_low": "2026-12-06T01:50:00Z",
            "utc_high": "2026-12-06T01:50:06Z",
            "sample_id": "NTP-A",
        },
    )
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    client.post("/api/clock/advance", json={"minutes": 15})
    before = client.get("/api/alarms/A1").json()
    assert before["status"] == "published"

    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T10:11:00",
            "utc_low": "2026-12-06T02:11:01Z",
            "utc_high": "2026-12-06T02:11:01Z",
            "sample_id": "NTP-BETTER",
        },
    )
    after = client.get("/api/alarms/A1").json()
    assert after["utc_window"] == before["utc_window"]
    assert after["published_at"] == before["published_at"]
    assert after["ignored_after_publish"] == ["NTP-BETTER"]


def test_inconsistent_samples_release_as_unverified(client):
    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T09:50:00",
            "utc_low": "2026-12-06T01:50:00Z",
            "utc_high": "2026-12-06T01:50:01Z",
            "sample_id": "S1",
        },
    )
    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T09:50:00",
            "utc_low": "2026-12-06T01:55:00Z",
            "utc_high": "2026-12-06T01:55:01Z",
            "sample_id": "S2",
        },
    )
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    client.post("/api/clock/advance", json={"minutes": 15})
    alarm = client.get("/api/alarms/A1").json()
    assert alarm["status"] == "unverified"
    assert alarm["inconsistent_samples"] is True
    assert alarm["utc_window"] is None


def test_bad_input_is_rejected_with_clear_codes(client):
    assert client.post("/api/alarms", json={"local_ts": "nope"}).status_code == 422
    assert (
        client.post(
            "/api/samples",
            json={
                "local_ts": "2026-12-06T09:50:00",
                "utc_low": "2026-12-06T01:50:01Z",
                "utc_high": "2026-12-06T01:50:00Z",
            },
        ).status_code
        == 422
    )
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    assert (
        client.post(
            "/api/alarms", json={"local_ts": "2026-12-06T10:13:00", "alarm_id": "A1"}
        ).status_code
        == 409
    )
    assert client.get("/api/alarms/missing").status_code == 404
    assert client.post("/api/clock/advance", json={"minutes": -1}).status_code == 422


def test_reset_clears_state_and_keeps_new_config(client):
    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A1"}
    )
    r = client.post("/api/demo/reset", json={"wait_cap_minutes": 5, "drift_ppm": 20})
    assert r.status_code == 200
    body = r.json()
    assert body["alarms"] == []
    assert body["samples"] == []
    assert body["config"]["wait_cap_minutes"] == 5
    assert body["config"]["drift_ppm"] == 20

    client.post(
        "/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "A2"}
    )
    released = client.post("/api/clock/advance", json={"minutes": 5}).json()["released"]
    assert [a["alarm_id"] for a in released] == ["A2"]


# ---------------------------------------------------------------------------
# Drift-cap change over HTTP
# ---------------------------------------------------------------------------

def _add_reading(client, sid: str, local: str, utc: str) -> None:
    r = client.post(
        "/api/samples",
        json={
            "local_ts": local,
            "utc_low": utc,
            "utc_high": utc,
            "sample_id": sid,
        },
    )
    assert r.status_code == 200, r.text


def test_new_endpoints_are_in_openapi(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/config/drift-cap/check" in paths
    assert "/api/config/drift-cap" in paths


def test_check_asks_for_samples_and_does_not_change_the_cap(client):
    r = client.post("/api/config/drift-cap/check", json={"drift_ppm": 500})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["needs_more_samples"] is True
    assert body["reason"] == "fewer_than_two_local_readings"
    assert client.get("/api/state").json()["config"]["drift_ppm"] == 75


def test_check_passes_for_a_consistent_round(client):
    _add_reading(client, "S1", "2026-12-06T09:50:00", "2026-12-06T01:50:00Z")
    _add_reading(client, "S2", "2026-12-06T10:00:00", "2026-12-06T02:00:00Z")
    r = client.post("/api/config/drift-cap/check", json={"drift_ppm": 1000})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["round"]["revision"] > 1
    witness = [w["sample_id"] for w in body["witness"]]
    assert witness == ["S1", "S2"]


def test_check_flags_the_non_adjacent_pair(client):
    # a/b and b/c each miss by ~1.1s at 1000 ppm; a/c misses by ~2.2s, so the
    # pair the dispatcher should look at is the non-adjacent a/c.

    def sample(sid: str, local: str, utc: str) -> None:
        assert client.post(
            "/api/samples",
            json={"local_ts": local, "utc_low": utc, "utc_high": utc, "sample_id": sid},
        ).status_code == 200

    sample("a", "2026-12-06T02:00:00Z", "2026-12-06T02:00:00Z")
    sample("b", "2026-12-06T02:15:00Z", "2026-12-06T02:15:02Z")
    sample("c", "2026-12-06T02:30:00Z", "2026-12-06T02:30:04Z")
    body = client.post("/api/config/drift-cap/check", json={"drift_ppm": 1000}).json()
    assert body["ok"] is False
    assert body["conflicting_sample_ids"] == ["a", "c"]
    assert body["conflicting_local_delta_seconds"] == pytest.approx(-1800.0)


def test_apply_uses_the_checked_round_and_commits(client):
    _add_reading(client, "S1", "2026-12-06T09:50:00", "2026-12-06T01:50:00Z")
    _add_reading(client, "S2", "2026-12-06T10:00:00", "2026-12-06T02:00:00Z")
    checked = client.post("/api/config/drift-cap/check", json={"drift_ppm": 500})
    body = checked.json()
    assert body["ok"] is True
    r = client.post(
        "/api/config/drift-cap",
        json={
            "drift_ppm": 500,
            "checked_round": body["round"]["round_id"],
            "checked_revision": body["round"]["revision"],
        },
    )
    assert r.status_code == 200, r.text
    applied = r.json()
    assert applied["drift_ppm"] == 500
    assert applied["previous_drift_ppm"] == 75
    assert applied["round"]["closed_reason"] == "drift_cap_changed"
    state = client.get("/api/state").json()
    assert state["config"]["drift_ppm"] == 500


def test_apply_is_refused_when_a_sample_arrives_after_the_check(client):
    _add_reading(client, "S1", "2026-12-06T09:50:00", "2026-12-06T01:50:00Z")
    _add_reading(client, "S2", "2026-12-06T10:00:00", "2026-12-06T02:00:00Z")
    checked = client.post("/api/config/drift-cap/check", json={"drift_ppm": 500}).json()
    # A late sample reaches the collector between check and apply.
    _add_reading(client, "LATE", "2026-12-06T09:58:00", "2026-12-06T01:58:00Z")
    r = client.post(
        "/api/config/drift-cap",
        json={
            "drift_ppm": 500,
            "checked_round": checked["round"]["round_id"],
            "checked_revision": checked["round"]["revision"],
        },
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["reason"] == "round_changed_retry"
    assert detail["current_revision"] > checked["round"]["revision"]
    assert client.get("/api/state").json()["config"]["drift_ppm"] == 75

    # Retrying against the new revision succeeds (the evidence still holds).
    fresh = client.post("/api/config/drift-cap/check", json={"drift_ppm": 500}).json()
    assert fresh["ok"] is True
    r = client.post(
        "/api/config/drift-cap",
        json={
            "drift_ppm": 500,
            "checked_round": fresh["round"]["round_id"],
            "checked_revision": fresh["round"]["revision"],
        },
    )
    assert r.status_code == 200


def test_apply_returns_the_conflicting_pair_and_keeps_the_old_cap(client):
    _add_reading(client, "S1", "2026-12-06T09:50:00", "2026-12-06T01:50:00Z")
    _add_reading(
        client, "S2", "2026-12-06T10:00:00", "2026-12-06T02:00:00.600Z"
    )
    checked = client.post("/api/config/drift-cap/check", json={"drift_ppm": 999}).json()
    assert checked["ok"] is False
    r = client.post(
        "/api/config/drift-cap",
        json={
            "drift_ppm": 999,
            "checked_round": checked["round"]["round_id"],
            "checked_revision": checked["round"]["revision"],
        },
    )
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["reason"] == "samples_contradict_new_cap"
    assert detail["conflicting_sample_ids"] == ["S1", "S2"]
    assert client.get("/api/state").json()["config"]["drift_ppm"] == 75


def test_drift_cap_range_is_one_to_one_thousand(client):
    _add_reading(client, "S1", "2026-12-06T09:50:00", "2026-12-06T01:50:00Z")
    _add_reading(client, "S2", "2026-12-06T10:00:00", "2026-12-06T02:00:00Z")
    assert client.post("/api/config/drift-cap/check", json={"drift_ppm": 0}).status_code == 422
    assert client.post("/api/config/drift-cap/check", json={"drift_ppm": 1001}).status_code == 422
    assert client.post("/api/config/drift-cap/check", json={"drift_ppm": 1}).json()["ok"] is True
    assert client.post("/api/config/drift-cap/check", json={"drift_ppm": 1000}).json()["ok"] is True


def test_published_alarm_label_survives_the_change_and_pending_is_recomputed(client):
    # An alarm published under 75 ppm keeps its window.
    _add_reading(client, "OLD", "2026-12-06T09:50:00", "2026-12-06T01:50:00Z")
    client.post("/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "PUB"})
    client.post("/api/clock/advance", json={"minutes": 15})
    published = client.get("/api/alarms/PUB").json()
    assert published["status"] == "published"
    old_window = published["utc_window"]

    # A consistent second reading makes a cap change provable; a new alarm is
    # still pending when the change lands.
    _add_reading(client, "NEW", "2026-12-06T10:00:00", "2026-12-06T02:00:00Z")
    client.post("/api/alarms", json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "PEND"})
    checked = client.post("/api/config/drift-cap/check", json={"drift_ppm": 1000}).json()
    assert checked["ok"] is True
    r = client.post(
        "/api/config/drift-cap",
        json={
            "drift_ppm": 1000,
            "checked_round": checked["round"]["round_id"],
            "checked_revision": checked["round"]["revision"],
        },
    )
    assert r.status_code == 200
    assert client.get("/api/alarms/PUB").json()["utc_window"] == old_window
    assert client.get("/api/alarms/PEND").json()["status"] == "pending"
    # The pending alarm's current estimate now uses the wider 1000 ppm slack.
    assert client.get("/api/alarms/PEND").json()["utc_accuracy_seconds"] > (
        old_window["half_width_seconds"]
    )
