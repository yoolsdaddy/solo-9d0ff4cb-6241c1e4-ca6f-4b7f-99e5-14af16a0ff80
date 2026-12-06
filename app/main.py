"""FastAPI surface for the gateway time-sync alarm drill.

Everything here is a thin translation layer: timestamps in, :class:`DrillStore`
calls, JSON out.  The drill's time semantics live in ``app/timeline.py`` and
``app/store.py``.

Walkthrough in ``/docs`` (matches ``scripts/demo.py``):
1. ``POST /api/demo/reset`` -- virtual clock starts at 10:00 gateway time.
2. ``POST /api/alarms`` with local 10:12 -- status 待发布, no UTC claim yet.
3. ``POST /api/samples`` with an *older* local reading -- its anchor stays at
   its own stamp; arriving now makes it a late sample, which is the point.
4. ``POST /api/clock/advance`` by 15 -- the alarm publishes with its UTC
   window and half-width accuracy.  A later sharper sample cannot rewrite it.
5. A second alarm with no sync sample releases as 待核 at the cap, keeping its
   original local time label.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Optional

from fastapi import FastAPI, HTTPException, Path
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, model_validator

from .store import ConfigChangeConflict, DrillStore, DriftCheckFailed
from .timeline import MAX_DRIFT_PPM, MIN_DRIFT_PPM, parse_instant, parse_utc

UTC = timezone.utc
DEFAULT_OFFSET_MINUTES = 480  # gateway in UTC+08:00

app = FastAPI(
    title="机房网关断源对时告警演练",
    version="1.0.0",
    description=(
        "Gateway lost its time source: alarms still have to reach the "
        "dispatcher, and the dispatcher has to know how precise the alarm "
        "time is.\n\n"
        "Times: `local_ts` is a *gateway local wall reading*; append an "
        "offset (`2026-12-06T10:00:00+08:00`) or submit a naive reading and "
        "supply `local_offset_minutes` (default 480).  `utc_low`/`utc_high` "
        "bound the true UTC instant of a sync sample and are parsed as UTC "
        "unless they carry an offset.\n\n"
        "Status: `待发布` (pending, waiting for samples or the cap), "
        "`已发布` (published with a UTC window), `待核` (published but no "
        "usable UTC range -- original local time is kept, flag for manual "
        "verification).\n\n"
        "Each alarm always carries its original gateway-local reading.  "
        "`utc_window` is frozen at publication (`window_final`); "
        "`review_utc_window` is what the currently known samples would say and "
        "is informational only.\n\n"
        "Drift-cap change (1..1000 ppm): `POST /api/config/drift-cap/check` "
        "tests a proposed cap against the current round without changing "
        "anything.  It needs at least two distinct local readings (otherwise "
        "`needs_more_samples`).  Each sample must have a real instant in its "
        "own UTC range, all instants must hold simultaneously, and every pair "
        "`(i, j)` must satisfy `|E - D| <= r*|E|` with `D = L_i - L_j`, "
        "`E = T_i - T_j`, `r = ppm*1e-6`; equal local readings share one true "
        "instant.  On a contradiction the response names the two sample ids "
        "(`conflicting_sample_ids`, the pair with the largest miss, even when "
        "they are not adjacent).  `POST /api/config/drift-cap` then commits "
        "with the round id/revision from the check; if samples arrived in "
        "between, it answers 409 `round_changed_retry` and the cap is unchanged. "
        "The new cap takes effect for not-yet-published alarms (recomputed "
        "immediately); already published alarms keep their original UTC label."
    ),
)

store = DrillStore(
    initial_clock=datetime(2026, 12, 6, 2, 0, tzinfo=UTC),  # 10:00 gateway
    gateway_offset_minutes=DEFAULT_OFFSET_MINUTES,
)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class ClockAdvance(BaseModel):
    minutes: float = Field(
        ..., gt=0, le=1440,
        description="Virtual minutes to move the drill clock forward.",
        json_schema_extra={"examples": [5]},
    )


class ResetRequest(BaseModel):
    clock_utc: Optional[str] = Field(
        default=None,
        description="Initial virtual clock in UTC (e.g. 2026-12-06T02:00:00Z). "
        "Defaults to 2026-12-06T02:00:00Z (10:00 at the gateway).",
        json_schema_extra={"examples": ["2026-12-06T02:00:00Z"]},
    )
    drift_ppm: Optional[float] = Field(
        default=None, ge=1, le=1000,
        description="Maximum local clock drift rate, parts per million.",
        json_schema_extra={"examples": [75]},
    )
    wait_cap_minutes: Optional[float] = Field(
        default=None, gt=0, le=240,
        description="Maximum wait after receipt before publishing.",
        json_schema_extra={"examples": [15]},
    )
    target_accuracy_seconds: Optional[float] = Field(
        default=None, gt=0, le=600,
        description="Optional early-release threshold: publish before the cap "
        "once the UTC window half-width is at most this many seconds. Omit to "
        "always wait out the cap.",
        json_schema_extra={"examples": [10]},
    )


class SampleCreate(BaseModel):
    local_ts: str = Field(
        ..., description="Gateway local clock reading of the sync reply.",
        json_schema_extra={"examples": ["2026-12-06T09:40:00"]},
    )
    utc_low: str = Field(
        ..., description="Lower bound of the true UTC instant of local_ts.",
        json_schema_extra={"examples": ["2026-12-06T01:40:02Z"]},
    )
    utc_high: str = Field(
        ..., description="Upper bound of the true UTC instant of local_ts.",
        json_schema_extra={"examples": ["2026-12-06T01:40:06Z"]},
    )
    local_offset_minutes: Optional[int] = Field(
        default=None,
        description="Fixed offset for a naive local_ts (default 480 = +08:00).",
        json_schema_extra={"examples": [480]},
    )
    sample_id: Optional[str] = Field(
        default=None, min_length=1, max_length=64,
        description="Optional caller-supplied id; generated when omitted.",
        json_schema_extra={"examples": ["ntp-0940"]},
    )

    @model_validator(mode="after")
    def _check(self) -> "SampleCreate":
        if parse_utc(self.utc_low) > parse_utc(self.utc_high):
            raise ValueError("utc_low must not be after utc_high")
        return self


class DriftCheckRequest(BaseModel):
    drift_ppm: float = Field(
        ..., ge=MIN_DRIFT_PPM, le=MAX_DRIFT_PPM,
        description="Proposed maximum local clock drift, parts per million "
        "(same 1..1000 ppm range as the drill configuration).",
        json_schema_extra={"examples": [500]},
    )


class DriftApplyRequest(BaseModel):
    drift_ppm: float = Field(
        ..., ge=MIN_DRIFT_PPM, le=MAX_DRIFT_PPM,
        description="New maximum local clock drift, parts per million.",
        json_schema_extra={"examples": [500]},
    )
    checked_round: int = Field(
        ..., ge=1,
        description="round_id returned by the preceding check.",
        json_schema_extra={"examples": [1]},
    )
    checked_revision: int = Field(
        ..., ge=1,
        description="revision returned by the preceding check. If samples "
        "arrived since, the change is refused and must be re-checked.",
        json_schema_extra={"examples": [1]},
    )


class AlarmCreate(BaseModel):
    local_ts: str = Field(
        ..., description="Gateway local clock reading when the alarm fired.",
        json_schema_extra={"examples": ["2026-12-06T10:12:00"]},
    )
    local_offset_minutes: Optional[int] = Field(
        default=None,
        description="Fixed offset for a naive local_ts (default 480 = +08:00).",
        json_schema_extra={"examples": [480]},
    )
    alarm_id: Optional[str] = Field(
        default=None, min_length=1, max_length=64,
        json_schema_extra={"examples": ["GW-TEMP-HIGH"]},
    )
    report_lag_minutes: float = Field(
        default=0.0, ge=0, le=120,
        description="How stale the collector record was when it arrived. "
        "The waiting cap starts on receipt, not at the event.",
        json_schema_extra={"examples": [0]},
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _offset(body_offset: Optional[int]) -> int:
    return store.gateway_offset_minutes if body_offset is None else body_offset


def _parse_local(value: str, offset: Optional[int]) -> datetime:
    try:
        return parse_instant(value, offset_minutes=_offset(offset))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _parse_utc_endpoint(value: str) -> datetime:
    try:
        return parse_utc(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _domain_error(exc: ValueError) -> HTTPException:
    message = str(exc)
    if "duplicate" in message:
        return HTTPException(status_code=409, detail=message)
    return HTTPException(status_code=422, detail=message)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/healthz", summary="Liveness probe")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/api/state", summary="Virtual clock, alarms, samples and audit tail")
def get_state() -> dict:
    return store.state_view()


@app.post("/api/clock/advance", summary="Advance the virtual clock")
def advance_clock(body: ClockAdvance) -> dict:
    released = store.advance(body.minutes)
    return {"advanced_minutes": body.minutes, "released": released, "state": store.state_view()}


@app.post("/api/samples", summary="Submit a sync sample (may arrive late)")
def add_sample(body: SampleCreate) -> dict:
    local = _parse_local(body.local_ts, body.local_offset_minutes)
    low = _parse_utc_endpoint(body.utc_low)
    high = _parse_utc_endpoint(body.utc_high)
    try:
        state = store.add_sample(
            local_ts=local, utc_low=low, utc_high=high, sample_id=body.sample_id
        )
    except ValueError as exc:
        raise _domain_error(exc) from exc
    return {
        "sample": store.sample_view(state.sample),
        "alarms": store.state_view()["alarms"],
    }


@app.post("/api/alarms", summary="Record an alarm and start its waiting cap")
def add_alarm(body: AlarmCreate) -> dict:
    local = _parse_local(body.local_ts, body.local_offset_minutes)
    try:
        state = store.add_alarm(
            local_ts=local,
            alarm_id=body.alarm_id,
            report_lag_minutes=body.report_lag_minutes,
        )
    except ValueError as exc:
        raise _domain_error(exc) from exc
    return {"alarm": store.alarm_view(state.record.alarm_id)}


@app.get("/api/alarms/{alarm_id}", summary="Inspect one alarm")
def get_alarm(alarm_id: Annotated[str, Path(min_length=1)]) -> dict:
    view = store.alarm_view(alarm_id)
    if view is None:
        raise HTTPException(status_code=404, detail=f"unknown alarm {alarm_id!r}")
    return view


@app.post(
    "/api/config/drift-cap/check",
    summary="Check a proposed drift cap against the current round (read-only)",
)
def check_drift_cap_endpoint(body: DriftCheckRequest) -> dict:
    result = store.check_drift_cap(body.drift_ppm)
    view = result.as_view()
    view["round"] = store.round_view()
    view["current_drift_ppm"] = store.drift_ppm
    return view


@app.post(
    "/api/config/drift-cap",
    summary="Apply a new drift cap, re-verified against the same round",
    responses={
        409: {"description": "Round/samples moved, or too few distinct local "
               "readings (retry / add samples)"},
        422: {"description": "No contradicting pair found, but the proposed "
               "cap does not hold for the round"},
    },
)
def apply_drift_cap_endpoint(body: DriftApplyRequest) -> dict:
    try:
        return store.apply_drift_cap(
            body.drift_ppm,
            expected_round=body.checked_round,
            expected_revision=body.checked_revision,
        )
    except ConfigChangeConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "reason": "round_changed_retry",
                "message": str(exc),
                "checked_round": body.checked_round,
                "checked_revision": body.checked_revision,
                "current_round": store.round_id,
                "current_revision": exc.current_revision,
                "hint": "re-run /api/config/drift-cap/check and apply again",
            },
        ) from exc
    except DriftCheckFailed as exc:
        result = exc.result
        raise HTTPException(
            status_code=409 if result.needs_more_samples else 422,
            detail={
                "reason": result.reason,
                "message": "proposed drift cap does not hold for this round; "
                "the current cap is unchanged",
                **result.as_view(),
            },
        ) from exc
    except ValueError as exc:
        raise _domain_error(exc) from exc


@app.post("/api/demo/reset", summary="Reset the drill (optionally re-configure)")
def reset_drill(body: ResetRequest) -> dict:
    try:
        initial = (
            parse_utc(body.clock_utc)
            if body.clock_utc
            else datetime(2026, 12, 6, 2, 0, tzinfo=UTC)
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.drift_ppm is not None:
        store.drift_ppm = body.drift_ppm
    if body.wait_cap_minutes is not None:
        store.wait_cap_minutes = body.wait_cap_minutes
    store.target_accuracy_seconds = body.target_accuracy_seconds
    store.reset(initial_clock=initial)
    return store.state_view()
