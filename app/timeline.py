"""Core time-uncertainty model for the gateway time-sync alarm drill.

Only the standard library is used here.  FastAPI/pydantic live on top, so the
decision "what UTC instant did this alarm really happen at, and how sure are
we?" can be unit-tested without a web server.

Drill model
------------
* The gateway clock has lost time sync and keeps running on its own crystal.
* Every delivered alarm carries the *local* clock reading at which it fired.
* Sync samples ("对时样本") also carry a local reading, plus the UTC interval
  the true instant of that reading is believed to lie in.  A sample may be
  delivered late; its local reading is still the anchor -- lateness only
  affects when we can use it.
* The local clock is assumed monotone, with a bounded rate error of
  ``drift_ppm`` parts per million relative to true UTC.
* A sample taken at local L_s with true-UTC window [U_lo, U_hi] is projected to
  the alarm's local L_a: shift by the local delta D, widened on each end by
  |D| * r / (1 - r) seconds, where r = drift_ppm * 1e-6 (see
  :func:`project_sample_to_alarm` for the derivation).
* The alarm's UTC window is the intersection of all projected sample windows.
* With no non-empty intersection the alarm carries no time claim.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional, Sequence

UTC = timezone.utc

MIN_DRIFT_PPM = 1.0
MAX_DRIFT_PPM = 1000.0
_CHECK_TOLERANCE_SECONDS = 1e-6


# ---------------------------------------------------------------------------
# Timestamp helpers
# ---------------------------------------------------------------------------


def parse_instant(value: str, *, offset_minutes: int | None = None) -> datetime:
    """Parse an ISO-8601 instant.

    An explicit UTC offset (``Z`` / ``+08:00``) wins.  A naive timestamp needs
    ``offset_minutes`` (fixed gateway-local offset) -- we never silently guess
    a timezone in this drill.
    """
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        if offset_minutes is None:
            raise ValueError(
                f"timestamp {value!r} has no UTC offset and offset_minutes "
                "was not supplied"
            )
        dt = dt.replace(tzinfo=offset_minutes_to_tz(offset_minutes))
    return dt


def parse_utc(value: str) -> datetime:
    """Parse a UTC range endpoint; naive input is read as UTC."""
    dt = parse_instant(value, offset_minutes=0) if _is_naive(value) else parse_instant(value)
    return dt.astimezone(UTC)


def _is_naive(value: str) -> bool:
    raw = value.strip().rstrip("Zz")
    try:
        return datetime.fromisoformat(raw).tzinfo is None
    except ValueError:
        return False


def offset_minutes_to_tz(offset: float | int) -> timezone:
    if offset != int(offset):
        raise ValueError("local_offset_minutes must be a whole number")
    return timezone(timedelta(minutes=int(offset)))


def format_instant(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds")


def format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def project_utc_window(
    low: datetime, high: datetime, delta: "timedelta", drift_ppm: float
) -> tuple[datetime, datetime]:
    """Shift a UTC window by ``delta`` and widen it for bounded clock drift.

    Derivation: let θ be the gateway clock offset with rate bound
    ``r = drift_ppm * 1e-6``.  The error in shifting a sample's true instant by
    the *local* delta D is ``E = -(θ(T_a) - θ(T_s))`` with
    ``|E| <= r|T_a - T_s| = r|D + E| <= r|D| + r|E|``, hence
    ``|E| <= r|D| / (1 - r)``.  This is the slack added to both ends.  ``r|D|``
    alone would understate it slightly; the factor keeps the bound honest.
    """
    if not 0 <= drift_ppm:
        raise ValueError("drift_ppm must be non-negative")
    rate = drift_ppm * 1e-6
    if rate >= 1:
        raise ValueError("drift_ppm must be below 1,000,000")
    slack = timedelta(seconds=abs(delta.total_seconds()) * rate / (1 - rate))
    return low + delta - slack, high + delta + slack


def stable_id(prefix: str, *parts: object) -> str:
    payload = json.dumps(parts, sort_keys=True, default=str).encode()
    return f"{prefix}-{hashlib.sha256(payload).hexdigest()[:10]}"


# ---------------------------------------------------------------------------
# Data records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimeSample:
    """One NTP/PTP sample that reached the gateway recorder.

    ``local_ts`` -- local clock reading at which the reply was stamped.

    ``utc_low``/``utc_high`` -- the true-UTC interval for that reading.  It can
    be a hard bound (e.g. "the upstream source says +/-2s") or a soft accuracy
    claim; the drill treats it as a hard bound.

    Lateness is not stored here: a sample submitted at virtual clock ``now``
    with a local reading in the past *is* a late sample.  Its anchor never
    moves; that is the drill's central point.
    """

    sample_id: str
    local_ts: datetime
    utc_low: datetime
    utc_high: datetime

    def validate(self) -> None:
        if self.utc_low > self.utc_high:
            raise ValueError(f"{self.sample_id}: utc_low is after utc_high")
        if self.utc_high - self.utc_low > timedelta(minutes=60):
            raise ValueError(
                f"{self.sample_id}: UTC window wider than 60 minutes is not a "
                "sync sample"
            )

    @property
    def width_seconds(self) -> float:
        return (self.utc_high - self.utc_low).total_seconds()


@dataclass(frozen=True)
class AlarmRecord:
    """An alarm as written into the gateway log.

    ``report_lag_minutes`` is informational: how stale the collector's poll
    made the record by the time we saw it.  The post-receipt waiting cap starts
    when the record reaches the drill, not at the event.
    """

    alarm_id: str
    local_ts: datetime
    report_lag_minutes: float = 0.0


@dataclass(frozen=True)
class TimeRange:
    """UTC half-open interval [low, high)."""

    low: datetime
    high: datetime

    def __post_init__(self) -> None:
        if self.low.tzinfo is None or self.high.tzinfo is None:
            raise ValueError("TimeRange endpoints must be timezone-aware")
        if self.low > self.high:
            raise ValueError("TimeRange low is after high")

    @property
    def width_seconds(self) -> float:
        return (self.high - self.low).total_seconds()

    @property
    def empty(self) -> bool:
        return self.low == self.high

    def intersect(self, other: "TimeRange") -> Optional["TimeRange"]:
        low = max(self.low, other.low)
        high = min(self.high, other.high)
        if low >= high:
            return None
        return TimeRange(low, high)


# ---------------------------------------------------------------------------
# Projection and intersection
# ---------------------------------------------------------------------------


def project_sample_to_alarm(
    sample: TimeSample, alarm: AlarmRecord, drift_ppm: float
) -> tuple[TimeRange, dict]:
    """Shift a sample's UTC window to the alarm's local reading and widen it.

    Both readings are on the same monotone gateway clock.  Moving from local
    L_s to local L_a shifts the true instant by D = L_a - L_s; the bounded
    clock rate error adds the widening computed by
    :func:`project_utc_window` to both ends, unconditionally (conservative for
    either sign of D).
    """
    delta = alarm.local_ts - sample.local_ts
    delta_s = delta.total_seconds()
    rate = drift_ppm * 1e-6
    lo, hi = project_utc_window(
        sample.utc_low, sample.utc_high, delta, drift_ppm
    )
    if rate >= 1:
        raise ValueError("drift_ppm must be below 1,000,000")
    slack = timedelta(seconds=abs(delta_s) * rate / (1 - rate))
    return TimeRange(lo, hi), {
        "sample_id": sample.sample_id,
        "local_delta_seconds": round(delta_s, 3),
        "drift_slack_seconds": round(slack.total_seconds(), 6),
        "projected_low_utc": format_utc(lo),
        "projected_high_utc": format_utc(hi),
    }


def intersect_ranges(ranges: Iterable[TimeRange]) -> Optional[TimeRange]:
    result: Optional[TimeRange] = None
    for rng in ranges:
        result = rng if result is None else result.intersect(rng)
        if result is None:
            return None
    return result


@dataclass
class Estimate:
    """What we can say about one alarm right now."""

    alarm_id: str
    alarm_local_ts: datetime
    window: Optional[TimeRange]  # UTC intersection, None => no claim
    usable_samples: list[str] = field(default_factory=list)
    rejected_samples: list[str] = field(default_factory=list)
    inconsistent: bool = False
    projections: list[dict] = field(default_factory=list)

    @property
    def accuracy_seconds(self) -> Optional[float]:
        """Half-width: the +/- claim a dispatcher can quote."""
        if self.window is None:
            return None
        return self.window.width_seconds / 2.0


def estimate_alarm(
    alarm: AlarmRecord, samples: Iterable[TimeSample], drift_ppm: float
) -> Estimate:
    """Project every sample to the alarm's local reading and intersect."""
    projected: list[TimeRange] = []
    usable: list[str] = []
    rejected: list[str] = []
    details: list[dict] = []

    for sample in samples:
        try:
            sample.validate()
        except ValueError:
            rejected.append(sample.sample_id)
            continue
        rng, dbg = project_sample_to_alarm(sample, alarm, drift_ppm)
        projected.append(rng)
        usable.append(sample.sample_id)
        details.append(dbg)

    window = intersect_ranges(projected)
    return Estimate(
        alarm_id=alarm.alarm_id,
        alarm_local_ts=alarm.local_ts,
        window=window,
        usable_samples=usable,
        rejected_samples=rejected,
        inconsistent=bool(projected) and window is None,
        projections=details,
    )



# ---------------------------------------------------------------------------
# Gate check for a proposed drift cap
# ---------------------------------------------------------------------------
#
# Before a dispatcher may change the gateway's drift cap, the sync samples of
# the current round are used as a self-consistency proof for the *new* cap.
#
# Pairwise condition (the dispatcher's rule, true-UTC domain):
#
#     D = L_i - L_j        local-reading difference
#     E = T_i - T_j        true-UTC difference of the same two samples
#     |E - D| <= r * |E|   with r = drift_ppm * 1e-6
#
# Equivalently, for D > 0, E must lie in [D/(1+r), D/(1-r)]; for D < 0 the
# interval is mirrored.  (D = 0 forces E = 0: "同一本地读数对应同一真实时刻"
# is exactly the D = 0 band.)
#
# Each sample must first have a real instant available in its own UTC range.
# "整组取值须同时成立" means one true instant per sample has to satisfy the
# range constraints and every pairwise band at once.  Those are difference
# constraints, so the check is an STP:
#
#     node S  == fixed origin (x_S = 0), node i == true instant of sample i
#     x_i - x_S <= U_i^hi        (upper end of the sample's UTC range)
#     x_S - x_i <= -U_i^lo       (lower end)
#     x_i - x_j <= b_ij          (pairwise upper band)
#     x_j - x_i <= -a_ij         (pairwise lower band)
#
# Feasible iff there is no negative cycle.  A source-to-node shortest-path
# solution is then a concrete simultaneous witness, which the caller gets as
# ``conforming_true_utc`` per sample.
#
# Reporting a contradiction: a pair whose own range/band intersection is empty
# is a genuine pair conflict.  When all pairs pass, any negative cycle involves
# at least two samples; the two ids on that cycle are reported instead.
#
# Fewer than two distinct local readings cannot prove a rate at all -> ask for
# more samples (``fewer_than_two_local_readings``).


@dataclass(frozen=True)
class DriftCheckResult:
    ok: bool
    drift_ppm: float
    checked_sample_ids: list[str] = field(default_factory=list)
    rejected_sample_ids: list[str] = field(default_factory=list)
    reason: str = ""
    offending_sample_ids: list[str] = field(default_factory=list)
    offending_local_delta_seconds: Optional[float] = None
    offending_true_delta_seconds: Optional[list[float]] = None
    witness: list[dict] = field(default_factory=list)

    @property
    def needs_more_samples(self) -> bool:
        return self.reason == "fewer_than_two_local_readings"

    def as_view(self) -> dict:
        return {
            "ok": self.ok,
            "proposed_drift_ppm": self.drift_ppm,
            "reason": self.reason,
            "needs_more_samples": self.needs_more_samples,
            "checked_sample_ids": list(self.checked_sample_ids),
            "rejected_sample_ids": list(self.rejected_sample_ids),
            "conflicting_sample_ids": list(self.offending_sample_ids),
            "conflicting_local_delta_seconds": self.offending_local_delta_seconds,
            "conflicting_true_delta_seconds": self.offending_true_delta_seconds,
            "witness": list(self.witness),
        }


def _check_tolerance_seconds() -> float:
    return 1e-6


def pair_true_delta_interval(
    local_delta_seconds: float, drift_ppm: float
) -> tuple[float, float]:
    """True-UTC delta band implied by a local delta under ``drift_ppm``.

    ``|E - D| <= r|E|`` is solved for E.  The band always contains D itself
    (when D != 0) and is wider the larger |D| is.
    """
    rate = drift_ppm * 1e-6
    if rate >= 1:
        raise ValueError("drift_ppm must be below 1,000,000")
    if local_delta_seconds > 0:
        return local_delta_seconds / (1 + rate), local_delta_seconds / (1 - rate)
    if local_delta_seconds < 0:
        return local_delta_seconds / (1 - rate), local_delta_seconds / (1 + rate)
    return 0.0, 0.0


def _true_delta_seconds(a: datetime, b: datetime) -> float:
    return (a - b).total_seconds()


def _window_delta_interval(a: TimeSample, b: TimeSample) -> tuple[float, float]:
    """Possible T_a - T_b (true delta) given only the two UTC ranges."""
    return (
        _true_delta_seconds(a.utc_low, b.utc_high),
        _true_delta_seconds(a.utc_high, b.utc_low),
    )


@dataclass
class _Constraint:
    src: int
    dst: int
    weight: float


def _difference_constraints(
    samples: Sequence[TimeSample], drift_ppm: float, origin: datetime
) -> list[_Constraint]:
    """Build the STP.  Node 0 is the fixed origin; nodes 1..n are samples.

    Weights are seconds relative to ``origin`` so the numbers stay modest and
    the witness remains exact at sub-microsecond scale.  Moving the origin is
    a gauge shift: feasibility and the witness shifted back are unchanged.
    """
    edges: list[_Constraint] = []
    for idx, s in enumerate(samples, start=1):
        # x_i - x_S <= U^hi   ->  edge S -> i with weight U^hi
        edges.append(
            _Constraint(0, idx, _true_delta_seconds(s.utc_high, origin))
        )
        # x_S - x_i <= -U^lo  ->  edge i -> S with weight -U^lo
        edges.append(
            _Constraint(idx, 0, -_true_delta_seconds(s.utc_low, origin))
        )
    for i, a in enumerate(samples, start=1):
        for j, b in enumerate(samples, start=1):
            if i == j:
                continue
            d = (a.local_ts - b.local_ts).total_seconds()
            lo, hi = pair_true_delta_interval(d, drift_ppm)
            edges.append(_Constraint(j, i, hi))
            edges.append(_Constraint(i, j, -lo))
    return edges


def _bellman_ford(
    n_nodes: int, edges: Sequence[_Constraint], source: int
) -> tuple[list[float], Optional[list[int]]]:
    """Shortest paths from ``source``; also returns a negative cycle if any.

    The returned cycle is a list of node ids in the order it was walked.  An
    edge from a node back to the source closes it; we report the nodes after
    the source (the sample nodes involved).
    """
    inf = float("inf")
    dist = [inf] * n_nodes
    prev = [-1] * n_nodes
    dist[source] = 0.0
    for _ in range(n_nodes):
        changed = False
        for e in edges:
            cand = dist[e.src] + e.weight
            if cand < dist[e.dst] - 1e-12:
                dist[e.dst] = cand
                prev[e.dst] = e.src
                changed = True
        if not changed:
            return dist, None
    # Still relaxing after n-1 rounds: a negative cycle exists.
    node = next(i for i in range(n_nodes) if dist[i] < inf)
    for _ in range(n_nodes):
        node = prev[node]
        if node < 0:
            return dist, None
    cycle = [node]
    cur = prev[node]
    while cur != node and cur >= 0:
        cycle.append(cur)
        cur = prev[cur]
    cycle.append(node)
    cycle.reverse()
    return dist, cycle


def _format_utc_precise(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def check_drift_cap(
    samples: Iterable[TimeSample], drift_ppm: float
) -> DriftCheckResult:
    """Decide whether the proposed cap holds for the whole sample set."""
    if not math.isfinite(drift_ppm):
        raise ValueError("drift_ppm must be finite")
    if not MIN_DRIFT_PPM <= drift_ppm <= MAX_DRIFT_PPM:
        raise ValueError(
            f"drift_ppm must be within {int(MIN_DRIFT_PPM)}..{int(MAX_DRIFT_PPM)} ppm"
        )
    rate = drift_ppm * 1e-6
    tol = _check_tolerance_seconds()

    accepted: list[TimeSample] = []
    rejected: list[str] = []
    for sample in samples:
        try:
            sample.validate()
        except ValueError:
            rejected.append(sample.sample_id)
            continue
        accepted.append(sample)
    accepted.sort(key=lambda s: (s.local_ts, s.sample_id))

    ids = [s.sample_id for s in accepted]
    distinct_readings = len({s.local_ts for s in accepted})

    # Every sample must offer at least one real instant in its own range.
    for s in accepted:
        if s.utc_low > s.utc_high:  # defensive: validate() already rejects
            return DriftCheckResult(
                ok=False,
                drift_ppm=drift_ppm,
                checked_sample_ids=ids,
                rejected_sample_ids=rejected,
                reason="sample_has_no_true_instant",
                offending_sample_ids=[s.sample_id, s.sample_id],
                offending_local_delta_seconds=0.0,
                offending_true_delta_seconds=None,
            )

    # 1. Pair conflicts first: these are the contradictions we can pin on two
    #    ids.  Keep the widest miss if several pairs fail.
    worst: Optional[tuple[float, TimeSample, TimeSample, float, float, float]] = None
    for i, a in enumerate(accepted):
        for b in accepted[i + 1:]:
            d = (a.local_ts - b.local_ts).total_seconds()
            band_lo, band_hi = pair_true_delta_interval(d, drift_ppm)
            win_lo, win_hi = _window_delta_interval(a, b)
            overlap_lo = max(win_lo, band_lo)
            overlap_hi = min(win_hi, band_hi)
            miss = max(0.0, overlap_lo - overlap_hi)
            if miss > tol and (worst is None or miss > worst[0]):
                worst = (miss, a, b, overlap_lo, overlap_hi, d)
    if worst is not None:
        _, a, b, overlap_lo, overlap_hi, d = worst
        return DriftCheckResult(
            ok=False,
            drift_ppm=drift_ppm,
            checked_sample_ids=ids,
            rejected_sample_ids=rejected,
            reason="samples_contradict_new_cap",
            offending_sample_ids=[a.sample_id, b.sample_id],
            offending_local_delta_seconds=round(d, 6),
            offending_true_delta_seconds=[
                round(overlap_lo, 6),
                round(overlap_hi, 6),
            ],
        )

    # 2. Only now, if there are fewer than two local readings, the set still
    #    cannot prove a rate -- but if step 1 reported nothing, ask for more
    #    samples (a contradiction is always the more actionable answer).
    if distinct_readings < 2:
        return DriftCheckResult(
            ok=False,
            drift_ppm=drift_ppm,
            checked_sample_ids=ids,
            rejected_sample_ids=rejected,
            reason="fewer_than_two_local_readings",
        )

    # 3. Joint feasibility + witness via the STP.  Anchor the gauge at the
    #    earliest UTC low so the witness seconds stay small and exact.
    origin = min(s.utc_low for s in accepted)
    edges = _difference_constraints(accepted, drift_ppm, origin)
    dist, cycle = _bellman_ford(len(accepted) + 1, edges, source=0)
    if cycle is not None:
        sample_nodes = [n for n in cycle if n != 0]
        if len(sample_nodes) >= 2:
            pair = (sample_nodes[0], sample_nodes[-1])
        else:
            pair = (sample_nodes[0], sample_nodes[0]) if sample_nodes else (1, 1)
        pair_ids = [accepted[node - 1].sample_id for node in pair]
        return DriftCheckResult(
            ok=False,
            drift_ppm=drift_ppm,
            checked_sample_ids=ids,
            rejected_sample_ids=rejected,
            reason="samples_contradict_new_cap",
            offending_sample_ids=pair_ids,
        )

    # 4. Verify the witness against every constraint, and report it.
    witness_time = {
        s.sample_id: origin + timedelta(seconds=dist[idx])
        for idx, s in enumerate(accepted, start=1)
    }
    for s in accepted:
        t = witness_time[s.sample_id]
        if not (s.utc_low <= t <= s.utc_high):
            raise RuntimeError(
                f"internal: witness for {s.sample_id} left its UTC range"
            )
    for i, a in enumerate(accepted):
        for b in accepted[i + 1:]:
            d = (a.local_ts - b.local_ts).total_seconds()
            e = (witness_time[a.sample_id] - witness_time[b.sample_id]).total_seconds()
            if abs(e - d) > rate * abs(e) + tol:
                raise RuntimeError(
                    f"internal: witness violates pair {a.sample_id}/{b.sample_id}"
                )

    witness = [
        {
            "sample_id": s.sample_id,
            "local_ts": format_instant(s.local_ts),
            "utc_low": format_utc(s.utc_low),
            "utc_high": format_utc(s.utc_high),
            "conforming_true_utc": _format_utc_precise(witness_time[s.sample_id]),
        }
        for s in accepted
    ]
    return DriftCheckResult(
        ok=True,
        drift_ppm=drift_ppm,
        checked_sample_ids=ids,
        rejected_sample_ids=rejected,
        reason="cap_holds_for_all_samples",
        witness=witness,
    )
