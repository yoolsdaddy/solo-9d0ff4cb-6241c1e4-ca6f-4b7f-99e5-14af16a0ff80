#!/usr/bin/env python3
"""Drive the drill over HTTP: source loss, a late sample, the waiting cap.

Usage:  python scripts/demo.py [base_url]

Requires only the standard library, so it runs inside or outside the image.
Exit code is non-zero if any assertion about the drill's promises fails.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(
            f"{method} {path} -> {exc.code}: {exc.read().decode()}"
        ) from exc


def call_raw(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """Like :func:`call` but returns ``(status_code, json_body)`` for 4xx too."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def check(label: str, ok: bool) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        raise SystemExit(1)


def main() -> None:
    print(f"drill against {BASE}\n")

    # 1. Fresh drill, gateway in UTC+08:00, clock at 10:00 local.
    state = call("POST", "/api/demo/reset", {"drift_ppm": 75})
    check("reset: 10:00 gateway (02:00Z)",
          state["clock"]["gateway"].startswith("2026-12-06T10:00:00")
          and state["clock"]["utc"].startswith("2026-12-06T02:00:00"))

    # 2. Source is down.  An alarm fires; we only know the local reading.
    alarm = call("POST", "/api/alarms",
                 {"local_ts": "2026-12-06T10:12:00", "alarm_id": "GW-TEMP-HIGH"})["alarm"]
    check("alarm pending before the cap", alarm["status"] == "pending")
    check("pending alarm carries original local time",
          alarm["local_ts"].startswith("2026-12-06T10:12:00"))
    check("pending alarm makes no UTC claim", alarm["utc_window"] is None)

    # 3. A sync sample stamped 09:50 reaches the collector at 10:00: late by
    #    10 virtual minutes, but its anchor stays 09:50 local.
    sample = call("POST", "/api/samples", {
        "local_ts": "2026-12-06T09:50:00",
        "utc_low": "2026-12-06T01:50:09Z",
        "utc_high": "2026-12-06T01:50:11Z",
        "sample_id": "NTP-LATE",
    })["sample"]
    check("late sample flagged (600s)", sample["late_by_seconds"] == 600.0)
    check("late sample keeps its own local anchor",
          sample["local_ts"].startswith("2026-12-06T09:50:00"))
    check("alarm still pending until the cap",
          call("GET", "/api/alarms/GW-TEMP-HIGH")["status"] == "pending")

    # 4. Advance past the 15-minute cap: the alarm must publish.
    advance = call("POST", "/api/clock/advance", {"minutes": 15})
    check("cap released the alarm",
          [a["alarm_id"] for a in advance["released"]] == ["GW-TEMP-HIGH"])
    published = call("GET", "/api/alarms/GW-TEMP-HIGH")
    check("published with a UTC window", published["status"] == "published")
    check("window is UTC", published["utc_window"]["low"].endswith("Z"))
    width = published["utc_window"]["width_seconds"]
    check(f"accuracy quoted ({published['utc_accuracy_seconds']}s half-width)",
          published["utc_accuracy_seconds"] == round(width / 2, 3))
    first_window = published["utc_window"]

    # 5. A sharper sample arrives after publication.  The label must not move.
    call("POST", "/api/samples", {
        "local_ts": "2026-12-06T10:11:00",
        "utc_low": "2026-12-06T02:11:01Z",
        "utc_high": "2026-12-06T02:11:01Z",
        "sample_id": "NTP-SHARP",
    })
    after = call("GET", "/api/alarms/GW-TEMP-HIGH")
    check("published label frozen", after["utc_window"] == first_window)
    check("late sample recorded as ignored", after["ignored_after_publish"] == ["NTP-SHARP"])

    # 6. Second alarm with no sync at all -> 待核 at the cap, local time kept.
    call("POST", "/api/demo/reset", {"drift_ppm": 75})
    call("POST", "/api/alarms", {"local_ts": "2026-12-06T10:30:00", "alarm_id": "NO-SYNC"})
    advance = call("POST", "/api/clock/advance", {"minutes": 20})
    unverified = call("GET", "/api/alarms/NO-SYNC")
    check("no usable range -> 待核", unverified["status_label"] == "待核")
    check("待核 keeps original local time",
          unverified["local_ts"].startswith("2026-12-06T10:30:00"))
    check("待核 makes no UTC claim", unverified["utc_window"] is None)

    print("\nall drill promises held")


def main_drift_cap() -> None:
    """Dispatchers' drill: raise the drift cap only if the round proves it."""
    print(f"\ndrift-cap change against {BASE}\n")

    # A fresh round with two mutually consistent readings.
    state = call("POST", "/api/demo/reset", {"drift_ppm": 75})
    round_ = state["round"]
    call("POST", "/api/samples", {
        "local_ts": "2026-12-06T09:50:00", "utc_low": "2026-12-06T01:50:00Z",
        "utc_high": "2026-12-06T01:50:00Z", "sample_id": "S1",
    })
    call("POST", "/api/samples", {
        "local_ts": "2026-12-06T10:00:00", "utc_low": "2026-12-06T02:00:00Z",
        "utc_high": "2026-12-06T02:00:00Z", "sample_id": "S2",
    })

    before = round_["drift_ppm_in_effect"]
    checked = call("POST", "/api/config/drift-cap/check", {"drift_ppm": 500})
    check("check holds for the round", checked["ok"] is True)
    check("check names a joint witness", len(checked["witness"]) == 2)
    check("check alone does not change the cap",
          call("GET", "/api/state")["config"]["drift_ppm"] == before)

    # A late sample arrives before the dispatcher can commit: the staged
    # check is stale and the change must be retried.
    call("POST", "/api/samples", {
        "local_ts": "2026-12-06T09:58:00", "utc_low": "2026-12-06T01:58:00Z",
        "utc_high": "2026-12-06T01:58:00Z", "sample_id": "LATE",
    })
    code, refused = call_raw("POST", "/api/config/drift-cap", {
        "drift_ppm": 500,
        "checked_round": checked["round"]["round_id"],
        "checked_revision": checked["round"]["revision"],
    })
    check("stale check is refused (409 round_changed_retry)",
          code == 409 and refused["detail"]["reason"] == "round_changed_retry")
    check("cap unchanged after refusal",
          call("GET", "/api/state")["config"]["drift_ppm"] == before)

    fresh = call("POST", "/api/config/drift-cap/check", {"drift_ppm": 500})
    applied = call("POST", "/api/config/drift-cap", {
        "drift_ppm": 500,
        "checked_round": fresh["round"]["round_id"],
        "checked_revision": fresh["round"]["revision"],
    })
    check("retry applies the new cap", applied["drift_ppm"] == 500)
    check("the applied cap is recorded with its evidence",
          applied["round"]["drift_ppm_basis"]["checked_sample_ids"]
          == ["S1", "LATE", "S2"])

    # A pending alarm is recalculated at once; a published one keeps its label.
    call("POST", "/api/alarms", {"local_ts": "2026-12-06T10:12:00", "alarm_id": "PEND"})
    pending = call("GET", "/api/alarms/PEND")
    check("pending alarm recomputed under the new cap",
          pending["status"] == "pending" and pending["utc_window"] is not None)

    # Non-adjacent contradiction: a/b and b/c miss slightly, a/c the most.
    call("POST", "/api/demo/reset", {"drift_ppm": 75})
    for sid, local, utc in (
        ("a", "2026-12-06T02:00:00Z", "2026-12-06T02:00:00Z"),
        ("b", "2026-12-06T02:15:00Z", "2026-12-06T02:15:02Z"),
        ("c", "2026-12-06T02:30:00Z", "2026-12-06T02:30:04Z"),
    ):
        call("POST", "/api/samples", {
            "local_ts": local, "utc_low": utc, "utc_high": utc, "sample_id": sid,
        })
    conflict = call("POST", "/api/config/drift-cap/check", {"drift_ppm": 1000})
    check("non-adjacent pair a/c reported",
          conflict["conflicting_sample_ids"] == ["a", "c"])
    check("cap unchanged after a conflict",
          call("GET", "/api/state")["config"]["drift_ppm"] == 75)


if __name__ == "__main__":
    main()
    main_drift_cap()
