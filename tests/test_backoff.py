"""Tests for adaptive backoff and circuit breaker functionality."""

import logging

from pingpanda_core.backoff import FailureTracker


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_backoff_allows_first_check():
    """First check for a target should always be allowed."""
    tracker = FailureTracker(enable_backoff=True, min_backoff_seconds=10.0)

    assert tracker.should_check("test-target") is True


def test_backoff_after_first_failure_uses_min_backoff():
    """First failure waits exactly 1x min_backoff before allowing a retry."""
    clock = FakeClock()
    tracker = FailureTracker(
        enable_backoff=True,
        min_backoff_seconds=10.0,
        max_backoff_seconds=300.0,
        clock=clock,
    )

    assert tracker.should_check("test-target") is True
    tracker.record_result("test-target", False)

    assert tracker.get_state("test-target")["backoff_multiplier"] == 1.0
    assert tracker.should_check("test-target") is False

    clock.advance(9.9)
    assert tracker.should_check("test-target") is False

    clock.advance(0.2)
    assert tracker.should_check("test-target") is True


def test_circuit_breaker_opens_and_half_opens():
    """Circuit should open after threshold failures and half-open after cooldown."""
    clock = FakeClock()
    tracker = FailureTracker(
        enable_backoff=True,
        min_backoff_seconds=10.0,
        circuit_threshold=3,
        circuit_cooldown_seconds=60.0,
        clock=clock,
    )

    target = "failing-target"

    # Failure 1 -> backoff 10s (1x)
    assert tracker.should_check(target) is True
    tracker.record_result(target, False)
    clock.advance(10.0)

    # Failure 2 -> backoff 20s (2x)
    assert tracker.should_check(target) is True
    tracker.record_result(target, False)
    clock.advance(20.0)

    # Failure 3 -> circuit opens
    assert tracker.should_check(target) is True
    tracker.record_result(target, False)

    assert tracker.get_state(target)["is_circuit_open"] is True
    assert tracker.should_check(target) is False

    clock.advance(59.9)
    assert tracker.should_check(target) is False

    clock.advance(0.2)
    assert tracker.should_check(target) is True
    assert tracker.get_state(target)["is_circuit_open"] is False


def test_success_resets_backoff():
    """Success should reset consecutive failures and backoff."""
    clock = FakeClock()
    tracker = FailureTracker(
        enable_backoff=True, min_backoff_seconds=10.0, clock=clock
    )

    target = "flaky-target"

    tracker.record_result(target, False)
    assert tracker.should_check(target) is False

    clock.advance(10.0)
    tracker.record_result(target, True)

    assert tracker.should_check(target) is True
    state = tracker.get_state(target)
    assert state["consecutive_failures"] == 0
    assert state["backoff_multiplier"] == 1.0


def test_disabled_backoff_always_allows():
    """When backoff is disabled, all checks should be allowed."""
    tracker = FailureTracker(enable_backoff=False)

    target = "always-check"

    for _ in range(10):
        assert tracker.should_check(target) is True
        tracker.record_result(target, False)


def test_get_state_returns_info():
    """get_state should return target information."""
    clock = FakeClock()
    tracker = FailureTracker(enable_backoff=True, clock=clock)

    target = "monitored-target"

    assert tracker.get_state(target) is None

    tracker.should_check(target)
    state = tracker.get_state(target)
    assert state is not None
    assert state["target"] == target
    assert state["consecutive_failures"] == 0
    assert state["is_circuit_open"] is False

    tracker.record_result(target, False)
    state = tracker.get_state(target)
    assert state is not None
    assert state["consecutive_failures"] == 1


def test_exponential_backoff_multiplier():
    """Failure 1 uses 1x; failures 2..6 double up to the 32x cap."""
    clock = FakeClock()
    tracker = FailureTracker(
        enable_backoff=True,
        min_backoff_seconds=10.0,
        max_backoff_seconds=1000.0,
        circuit_threshold=20,
        clock=clock,
    )

    target = "backoff-test"
    tracker.should_check(target)

    expected_multipliers = [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 32.0]
    for expected in expected_multipliers:
        assert tracker.should_check(target) is True
        tracker.record_result(target, False)
        assert tracker.get_state(target)["backoff_multiplier"] == expected
        clock.advance(10.0 * expected)


def test_backoff_immune_to_wall_clock_jumps(monkeypatch):
    """Backoff uses monotonic time, not wall-clock time.time()."""
    clock = FakeClock(start=50.0)
    wall = [1_700_000_000.0]
    monkeypatch.setattr("pingpanda_core.backoff.time.time", lambda: wall[0])

    tracker = FailureTracker(
        enable_backoff=True, min_backoff_seconds=10.0, clock=clock
    )
    tracker.record_result("target", False)

    # Simulate a huge forward NTP jump on wall clock; monotonic clock didn't move.
    wall[0] += 3600.0
    assert tracker.should_check("target") is False

    clock.advance(10.0)
    assert tracker.should_check("target") is True


def test_circuit_breaker_logs_transitions(caplog):
    clock = FakeClock()
    logger_name = "pingpanda.tests.backoff"
    logger = logging.getLogger(logger_name)
    tracker = FailureTracker(
        enable_backoff=True,
        min_backoff_seconds=10.0,
        circuit_threshold=2,
        circuit_cooldown_seconds=60.0,
        clock=clock,
        logger=logger,
    )

    with caplog.at_level(logging.INFO, logger=logger_name):
        tracker.record_result("ping:1.1.1.1", False)
        clock.advance(10.0)
        tracker.record_result("ping:1.1.1.1", False)
        clock.advance(60.0)
        assert tracker.should_check("ping:1.1.1.1") is True
        tracker.record_result("ping:1.1.1.1", True)

    levels_and_msgs = [(r.levelno, r.getMessage()) for r in caplog.records]
    assert any(lvl == logging.WARNING and "Circuit opened for ping:1.1.1.1" in msg for lvl, msg in levels_and_msgs)
    assert any(lvl == logging.INFO and "Circuit half-open for ping:1.1.1.1" in msg for lvl, msg in levels_and_msgs)
    assert any(lvl == logging.INFO and "Backoff reset for ping:1.1.1.1" in msg for lvl, msg in levels_and_msgs)