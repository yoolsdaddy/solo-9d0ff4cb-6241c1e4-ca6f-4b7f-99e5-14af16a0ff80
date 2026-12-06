"""Unit tests for the drift projection and intersection engine.

Run:  python -m pytest -q
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.timeline import (
    AlarmRecord,
    TimeRange,
    TimeSample,
    estimate_alarm,
    intersect_ranges,
    parse_instant,
    parse_utc,
    project_sample_to_alarm,
)

UTC = timezone.utc


def dt(day: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 12, day, hh, mm, ss, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_parse_explicit_offsets_are_normalised_to_utc():
    assert parse_instant("2026-12-06T10:00:00+08:00") == dt(6, 2, 0)
    assert parse_instant("2026-12-06T02:00:00Z") == dt(6, 2, 0)


def test_parse_naive_requires_offset():
    with pytest.raises(ValueError):
        parse_instant("2026-12-06T10:00:00")
    assert parse_instant("2026-12-06T10:00:00", offset_minutes=480) == dt(6, 2, 0)


def test_parse_utc_defaults_naive_to_utc():
    assert parse_utc("2026-12-06T02:00:00") == dt(6, 2, 0)


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def test_projection_shifts_window_by_local_delta():
    sample = TimeSample("s1", dt(6, 1, 40), dt(6, 1, 40, 2), dt(6, 1, 40, 6))
    alarm = AlarmRecord("a1", dt(6, 2, 12))
    rng, dbg = project_sample_to_alarm(sample, alarm, drift_ppm=0)
    assert rng.low == dt(6, 2, 12, 2)
    assert rng.high == dt(6, 2, 12, 6)
    assert dbg["local_delta_seconds"] == pytest.approx(1920.0)


def test_projection_widens_by_drift_over_elapsed_local_time():
    sample = TimeSample("s1", dt(6, 1, 40), dt(6, 1, 40), dt(6, 1, 41))
    alarm = AlarmRecord("a1", dt(6, 2, 12))  # 32 minutes later
    rng, dbg = project_sample_to_alarm(sample, alarm, drift_ppm=75)
    # 1920s * 75ppm = 0.144s of true elapsed, divided by (1 - 75ppm) for the
    # self-consistent bound; applied on each side.
    expected_slack = 0.144 / (1 - 75 * 1e-6)
    # timedelta has microsecond resolution, hence the 1us tolerance.
    assert rng.width_seconds == pytest.approx(60 + 2 * expected_slack, abs=1e-6)
    assert dbg["drift_slack_seconds"] == pytest.approx(expected_slack, abs=1e-6)


def test_projection_is_symmetric_for_past_samples():
    # A sample stamped *after* the alarm is projected back; slack still applies.
    sample = TimeSample("s1", dt(6, 2, 30), dt(6, 2, 30), dt(6, 2, 31))
    alarm = AlarmRecord("a1", dt(6, 2, 12))
    rng, _ = project_sample_to_alarm(sample, alarm, drift_ppm=75)
    assert rng.low < dt(6, 2, 12) < rng.high
    slack = 18 * 60 * 75 / 1e6 / (1 - 75 * 1e-6)
    assert rng.width_seconds == pytest.approx(60 + 2 * slack, abs=1e-6)


# ---------------------------------------------------------------------------
# Intersection
# ---------------------------------------------------------------------------


def test_intersect_overlapping_ranges():
    a = TimeRange(dt(6, 2, 0), dt(6, 2, 10))
    b = TimeRange(dt(6, 2, 5), dt(6, 2, 20))
    assert intersect_ranges([a, b]) == TimeRange(dt(6, 2, 5), dt(6, 2, 10))


def test_intersect_returns_none_when_disjoint():
    a = TimeRange(dt(6, 2, 0), dt(6, 2, 5))
    b = TimeRange(dt(6, 2, 6), dt(6, 2, 10))
    assert intersect_ranges([a, b]) is None


def test_intersect_touching_ranges_are_empty_not_a_claim():
    a = TimeRange(dt(6, 2, 0), dt(6, 2, 5))
    b = TimeRange(dt(6, 2, 5), dt(6, 2, 10))
    assert a.intersect(b) is None


# ---------------------------------------------------------------------------
# estimate_alarm
# ---------------------------------------------------------------------------


def test_two_consistent_samples_narrow_the_window():
    alarm = AlarmRecord("a1", dt(6, 2, 12))
    s1 = TimeSample("s1", dt(6, 1, 40), dt(6, 1, 38), dt(6, 1, 42))
    s2 = TimeSample("s2", dt(6, 2, 30), dt(6, 2, 28), dt(6, 2, 32))
    est = estimate_alarm(alarm, [s1, s2], drift_ppm=0)
    # s1 projects to [02:10, 02:14], s2 to [02:10, 02:14]; intersection same.
    assert est.window == TimeRange(dt(6, 2, 10), dt(6, 2, 14))
    assert est.usable_samples == ["s1", "s2"]
    assert not est.inconsistent


def test_inconsistent_samples_yield_no_window():
    alarm = AlarmRecord("a1", dt(6, 2, 12))
    s1 = TimeSample("s1", dt(6, 1, 40), dt(6, 1, 40), dt(6, 1, 41))
    s2 = TimeSample("s2", dt(6, 1, 40), dt(6, 1, 50), dt(6, 1, 51))
    est = estimate_alarm(alarm, [s1, s2], drift_ppm=0)
    assert est.window is None
    assert est.inconsistent


def test_no_samples_means_no_window_and_not_inconsistent():
    est = estimate_alarm(AlarmRecord("a1", dt(6, 2, 12)), [], drift_ppm=0)
    assert est.window is None
    assert not est.inconsistent
    assert est.accuracy_seconds is None


def test_invalid_sample_is_rejected_not_fatal():
    alarm = AlarmRecord("a1", dt(6, 2, 12))
    good = TimeSample("good", dt(6, 1, 40), dt(6, 1, 39), dt(6, 1, 41))
    bad = TimeSample("bad", dt(6, 1, 40), dt(6, 1, 41), dt(6, 1, 39))
    est = estimate_alarm(alarm, [bad, good], drift_ppm=0)
    assert est.rejected_samples == ["bad"]
    assert est.window is not None


def test_drift_widens_intersection_under_large_gap():
    alarm = AlarmRecord("a1", dt(6, 2, 12))
    # An honest sample 2h before the alarm; a 1000ppm drift bound over 7200s is
    # 7.2s of slack, which must widen the projected window.
    sample = TimeSample("s1", dt(6, 0, 12), dt(6, 0, 12), dt(6, 0, 12, 2))
    est = estimate_alarm(alarm, [sample], drift_ppm=1000)
    assert est.window is not None
    slack = 7200 * 1000 * 1e-6 / (1 - 1000 * 1e-6)
    assert est.window.width_seconds == pytest.approx(2 + 2 * slack, abs=1e-6)


# ---------------------------------------------------------------------------
# Drift-cap gate check
# ---------------------------------------------------------------------------

from app.timeline import (  # noqa: E402  (grouped with this section)
    check_drift_cap,
    pair_true_delta_interval,
)


def _s(sid: str, local_s: float, true_s: float) -> TimeSample:
    """A sample at local instant ``local_s`` (seconds after 02:00) whose only
    possible true instant is ``true_s`` seconds after 02:00."""
    base = dt(6, 2, 0)
    return TimeSample(
        sid,
        base + timedelta(seconds=local_s),
        base + timedelta(seconds=true_s),
        base + timedelta(seconds=true_s),
    )


def test_pair_band_contains_the_local_delta_and_mirrors_for_negative():
    lo, hi = pair_true_delta_interval(600, 1000)
    assert lo == pytest.approx(600 / 1.001)
    assert hi == pytest.approx(600 / 0.999)
    lo, hi = pair_true_delta_interval(-600, 1000)
    assert lo == pytest.approx(-600 / 0.999)
    assert hi == pytest.approx(-600 / 1.001)


def test_no_sample_or_one_reading_asks_for_more_samples():
    assert check_drift_cap([], 500).needs_more_samples
    # Two ranges that cannot share an instant on one reading are themselves
    # a contradiction; otherwise the answer is "add samples".
    r = check_drift_cap([_s("a", 0, 0), _s("b", 0, 0.5)], 500)
    assert r.reason == "samples_contradict_new_cap"
    r = check_drift_cap(
        [
            TimeSample("a", dt(6, 2, 0), dt(6, 2, 0), dt(6, 2, 5)),
            TimeSample("b", dt(6, 2, 0), dt(6, 2, 1), dt(6, 2, 5)),
        ],
        500,
    )
    assert r.needs_more_samples
    assert not r.ok


def test_exact_samples_hold_across_the_whole_ppm_range():
    samples = [_s("a", 0, 1), _s("b", 600, 601)]
    assert check_drift_cap(samples, 1).ok
    assert check_drift_cap(samples, 1000).ok
    witness = {w["sample_id"]: w["conforming_true_utc"] for w in check_drift_cap(samples, 1000).witness}
    assert witness["a"].startswith("2026-12-06T02:00:01")
    assert witness["b"].startswith("2026-12-06T02:10:01")


def test_non_adjacent_pair_is_the_one_reported():
    # Same example as the API test: a/b and b/c each miss by ~1.1s, a/c by
    # ~2.2s, so the *non-adjacent* pair is the strongest contradiction.
    samples = [_s("a", 0, 0), _s("b", 900, 902), _s("c", 1800, 1804)]
    r = check_drift_cap(samples, 1000)
    assert not r.ok
    assert r.offending_sample_ids == ["a", "c"]
    assert r.offending_local_delta_seconds == pytest.approx(-1800.0)
    # No admissible true delta exists: the allowed band and the ranges' own
    # delta possibilities do not overlap (allowed [-1801.8, -1798.2], samples
    # force exactly -1804).
    assert r.offending_true_delta_seconds[1] < r.offending_true_delta_seconds[0]


def test_a_cap_within_the_samples_proven_rate_holds_and_one_above_fails():
    # 600s local delta with a 600.6s true delta is 1000ppm, not 1001ppm.
    samples = [_s("a", 0, 1), _s("b", 600, 601.6)]
    assert check_drift_cap(samples, 1000).ok
    assert not check_drift_cap(samples, 999).ok


def test_same_local_reading_must_map_to_the_same_true_instant():
    # D = 0 forces E = 0: two ranges that never share an instant conflict.
    r = check_drift_cap([_s("a", 0, 0), _s("b", 0, 10)], 1000)
    assert not r.ok
    assert r.offending_sample_ids == ["a", "b"]
    # Overlapping ranges on one reading are fine (either common instant works).
    r = check_drift_cap(
        [
            TimeSample("a", dt(6, 2, 0), dt(6, 2, 0), dt(6, 2, 2)),
            TimeSample("b", dt(6, 2, 0), dt(6, 2, 1), dt(6, 2, 3)),
        ],
        1000,
    )
    # It is compatible, but one reading cannot prove a rate yet.
    assert r.needs_more_samples


def test_witness_satisfies_every_pair_and_range():
    samples = [
        TimeSample("a", dt(6, 2, 0), dt(6, 2, 0), dt(6, 2, 4)),
        TimeSample("b", dt(6, 2, 7), dt(6, 2, 7), dt(6, 2, 11)),
        TimeSample("c", dt(6, 2, 20), dt(6, 2, 20), dt(6, 2, 24)),
    ]
    r = check_drift_cap(samples, 1000)
    assert r.ok
    times = {
        w["sample_id"]: parse_instant(w["conforming_true_utc"]) for w in r.witness
    }
    for s in samples:
        assert s.utc_low <= times[s.sample_id] <= s.utc_high
    for i, a in enumerate(samples):
        for b in samples[i + 1:]:
            d = (a.local_ts - b.local_ts).total_seconds()
            e = (times[a.sample_id] - times[b.sample_id]).total_seconds()
            assert abs(e - d) <= 1000e-6 * abs(e) + 1e-6


def test_invalid_sample_is_rejected_not_fatal_for_the_check():
    bad = TimeSample("bad", dt(6, 2, 0), dt(6, 2, 5), dt(6, 2, 1))
    r = check_drift_cap([bad, _s("a", 0, 0), _s("b", 60, 60)], 1000)
    assert r.rejected_sample_ids == ["bad"]
    assert r.ok


def test_drift_range_is_enforced_for_the_check():
    with pytest.raises(ValueError, match="1..1000 ppm"):
        check_drift_cap([_s("a", 0, 0), _s("b", 60, 60)], 0.5)
    with pytest.raises(ValueError, match="1..1000 ppm"):
        check_drift_cap([_s("a", 0, 0), _s("b", 60, 60)], 1000.5)
