import logging
from datetime import datetime, timedelta

import pytest

from pingpanda_core.notifications import NotificationManager, NotificationSettings
from pingpanda_core.persistence import PersistenceManager, StatsPersistenceSettings
from pingpanda_core.registry import BaseCheck, CheckDependencies
from pingpanda_core.stats import StatsManager, StatsSettings, TargetStats, format_duration


def _make_settings(tmp_path, persist: bool = False) -> StatsSettings:
    return StatsSettings(
        enable=True,
        summary_interval=0,
        log_enabled=False,
        log_file=str(tmp_path / "stats.log"),
        log_format="csv",
        log_max_size=1024,
        log_backup_count=1,
        persist=persist,
        flap_threshold=2,
        flap_window_seconds=300,
    )


def test_update_ip_detects_flapping(tmp_path):
    manager = StatsManager(logging.getLogger("pingpanda.tests.stats"), _make_settings(tmp_path))

    first = manager.update_ip("1.1.1.1", True)
    assert first.status_changed is True
    assert first.current_status == "up"
    assert first.is_flapping is False
    assert first.flapping_changed is False

    second = manager.update_ip("1.1.1.1", False)
    assert second.status_changed is True
    assert second.current_status == "down"
    assert second.is_flapping is True
    assert second.flapping_changed is True

    third = manager.update_ip("1.1.1.1", True)
    assert third.status_changed is True
    assert third.current_status == "up"
    assert third.is_flapping is True
    assert third.flapping_changed is False  # Still flapping, no change


def test_flapping_resolves_when_stable_after_window(tmp_path):
    manager = StatsManager(logging.getLogger("pingpanda.tests.stats"), _make_settings(tmp_path))

    manager.update_ip("1.1.1.1", True)
    second = manager.update_ip("1.1.1.1", False)
    assert second.is_flapping is True

    # Age status changes outside the 300s flapping window.
    old_time = datetime.now() - timedelta(seconds=600)
    stats = manager.target_stats["Ping:1.1.1.1"]
    stats.status_change_times = [old_time, old_time + timedelta(seconds=1)]

    # Status does NOT change (remains down), yet flapping should still resolve.
    stable = manager.update_ip("1.1.1.1", False)
    assert stable.status_changed is False
    assert stable.is_flapping is False
    assert stable.flapping_changed is True


@pytest.mark.asyncio
async def test_flapping_alerts_deliver_with_high_alert_threshold(monkeypatch, tmp_path):
    persistence = PersistenceManager(
        logging.getLogger("pingpanda.tests.stats"),
        base_dir=str(tmp_path),
        stats_settings=StatsPersistenceSettings(False, str(tmp_path / "unused.json")),
    )
    notifier = NotificationManager(
        logging.getLogger("pingpanda.tests.stats"),
        persistence,
        NotificationSettings(
            alert_threshold=3,
            notify_recovery=True,
            retry_attempts=1,
            retry_backoff=0,
            slack_webhook_url="https://hooks.slack.test/example",
        ),
    )
    sent = []

    async def fake_slack(title, message, status, session=None, **kwargs):
        sent.append((title, status))
        return True

    monkeypatch.setattr(notifier, "_send_slack", fake_slack)

    class StubApp:
        flap_threshold = 2
        flap_window_seconds = 300
        logger = logging.getLogger("pingpanda.tests.stats")

        async def send_notification(
            self, message, status, check_type, target, bypass_threshold=False
        ):
            await notifier.notify(
                message,
                status=status,
                check_type=check_type,
                target=target,
                bypass_threshold=bypass_threshold,
            )

    class StubCheck(BaseCheck):
        check_name = "Ping"
        is_enabled = True
        targets = ["1.1.1.1"]

        async def _check_single(self, target):
            pass

    stats_manager = StatsManager(
        logging.getLogger("pingpanda.tests.stats"), _make_settings(tmp_path)
    )
    check = StubCheck(CheckDependencies(app=StubApp(), stats=stats_manager))

    await check._record_stats_result("1.1.1.1", True)
    await check._record_stats_result("1.1.1.1", False)
    assert len(sent) == 1
    assert sent[0][1] == "error"

    # Age out changes and verify resolved flapping alert also fires.
    old_time = datetime.now() - timedelta(seconds=600)
    stats_manager.target_stats["Ping:1.1.1.1"].status_change_times = [old_time, old_time]
    await check._record_stats_result("1.1.1.1", False)
    assert len(sent) == 2
    assert sent[1][1] == "ok"


def test_initial_down_records_downtime_event(tmp_path):
    manager = StatsManager(logging.getLogger("pingpanda.tests.stats"), _make_settings(tmp_path))

    result = manager.update_ip("10.0.0.1", False)
    assert result.status_changed is True
    stats = manager.target_stats["Ping:10.0.0.1"]
    assert stats.current_status == "down"
    assert stats.downtime_events == 1
    assert len(stats.downtime_periods) == 1
    assert "end" not in stats.downtime_periods[0]


def test_stats_persistence_round_trip_preserves_timestamps(tmp_path):
    stats_path = tmp_path / "stats.json"
    persistence = PersistenceManager(
        logging.getLogger("pingpanda.tests.stats"),
        base_dir=str(tmp_path),
        stats_settings=StatsPersistenceSettings(True, str(stats_path)),
    )
    settings = _make_settings(tmp_path, persist=True)
    manager = StatsManager(
        logging.getLogger("pingpanda.tests.stats"), settings, persistence=persistence
    )

    t0 = datetime.now() - timedelta(seconds=120)
    t1 = datetime.now() - timedelta(seconds=60)
    t2 = datetime.now() - timedelta(seconds=10)
    from pingpanda_core.stats import TargetStats

    ts = TargetStats("Ping:1.1.1.1")
    ts.last_check_time = t0
    ts._status_start_time = t0
    ts.update_status("up", timestamp=t0)
    ts.update_status("down", timestamp=t1)
    ts.update_status("down", timestamp=t2)
    manager.target_stats["Ping:1.1.1.1"] = ts

    manager.save()

    reloaded = StatsManager(
        logging.getLogger("pingpanda.tests.stats"), settings, persistence=persistence
    )
    reloaded.load()
    loaded = reloaded.target_stats["Ping:1.1.1.1"]
    assert loaded.last_check_time == t2
    assert loaded._status_start_time == t1
    assert loaded.status_change_times == [t0, t1]
    assert loaded.downtime_events == 1
    assert loaded.total_uptime == pytest.approx(60.0)
    assert loaded.total_downtime == pytest.approx(50.0)


def test_output_summary_logs_stats(tmp_path, caplog):
    logger_name = "pingpanda.tests.stats.summary"
    manager = StatsManager(logging.getLogger(logger_name), _make_settings(tmp_path))
    manager.update_ip("1.1.1.1", True)
    manager.update_ip("1.1.1.1", False)

    with caplog.at_level(logging.INFO, logger=logger_name):
        manager.output_summary()

    assert "PingPanda Target Statistics Summary" in caplog.text
    assert "1/1 targets UP" in caplog.text or "0/1 targets UP" in caplog.text


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (-5, "0.0s"),
        (12.34, "12.3s"),
        (65, "1m 5s"),
        (3661, "1h 1m 1s"),
        (90061, "1d 1h 1m"),
    ],
)
def test_format_duration(seconds, expected):
    assert format_duration(seconds) == expected


def test_output_summary_uses_human_durations_and_dates(tmp_path, caplog):
    logger_name = "pingpanda.tests.stats.human_summary"
    manager = StatsManager(logging.getLogger(logger_name), _make_settings(tmp_path))

    t0 = datetime(2026, 12, 23, 10, 0, 0)
    t1 = datetime(2026, 12, 23, 10, 5, 0)
    t2 = datetime(2026, 12, 23, 11, 10, 30)

    ts = TargetStats("Ping:1.1.1.1")
    ts.last_check_time = t0
    ts._status_start_time = t0
    ts.update_status("up", timestamp=t0)
    ts.update_status("down", timestamp=t1)
    ts.update_status("up", timestamp=t2)
    manager.target_stats["Ping:1.1.1.1"] = ts

    with caplog.at_level(logging.INFO, logger=logger_name):
        manager.output_summary()

    assert "Total Uptime: 5m 0s" in caplog.text
    assert "Total Downtime: 1h 5m 30s" in caplog.text
    assert "Last change: 2026-12-23 11:10:30" in caplog.text
    assert "2026-12-23 10:05:00 - 2026-12-23 11:10:30 (1h 5m 30s)" in caplog.text
