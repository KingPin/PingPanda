"""Tests for graceful shutdown (SIGTERM) and periodic stats persistence."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from pingpanda_core.app import PingPanda


@pytest.mark.asyncio
async def test_run_exits_gracefully_on_stop_event_and_cleans_up(tmp_path):
    stats_file = tmp_path / "stats.json"
    app = PingPanda(
        {
            "LOG_DIR": str(tmp_path),
            "LOG_TO_FILE": "false",
            "ENABLE_DNS": "false",
            "ENABLE_PING": "false",
            "ENABLE_WEBSITE_CHECK": "false",
            "ENABLE_SSL_CHECK": "false",
            "ENABLE_ADVANCED_STATS": "true",
            "PERSIST_STATS": "true",
            "STATS_PERSISTENCE_FILE": str(stats_file),
            "INTERVAL": "60",
            "JITTER_SECONDS": "0",
        }
    )

    closed_checks = []

    class DummyCheck:
        async def run(self):
            assert app._stop_event is not None
            app.stats_manager.update_ip("1.1.1.1", True)
            app._stop_event.set()

        async def close(self):
            closed_checks.append(True)

    dummy = DummyCheck()
    app._check_instances = {"dummy": dummy}
    app._check_jobs = [dummy.run]

    await asyncio.wait_for(app.run(), timeout=2.0)

    assert closed_checks == [True]
    assert app.http_session is None
    assert app.dns_resolver is None
    assert Path(stats_file).exists()


def test_maybe_save_stats_persists_periodically(monkeypatch, tmp_path):
    stats_file = tmp_path / "stats.json"
    app = PingPanda(
        {
            "LOG_DIR": str(tmp_path),
            "LOG_TO_FILE": "false",
            "ENABLE_ADVANCED_STATS": "true",
            "PERSIST_STATS": "true",
            "SUMMARY_INTERVAL_SECONDS": "30",
            "STATS_PERSISTENCE_FILE": str(stats_file),
        }
    )
    app.stats_manager.save = MagicMock()

    now = [100.0]
    monkeypatch.setattr("pingpanda_core.app.time.monotonic", lambda: now[0])
    app._last_stats_save = 100.0

    # Before interval elapses -> no save.
    now[0] = 120.0
    app._maybe_save_stats()
    app.stats_manager.save.assert_not_called()

    # After interval elapses -> saves and advances watermark.
    now[0] = 130.0
    app._maybe_save_stats()
    app.stats_manager.save.assert_called_once()
    assert app._last_stats_save == 130.0


@pytest.mark.asyncio
async def test_run_once_executes_single_cycle_and_cleans_up(tmp_path):
    app = PingPanda(
        {
            "LOG_DIR": str(tmp_path),
            "LOG_TO_FILE": "false",
            "ENABLE_DNS": "false",
            "ENABLE_PING": "false",
            "ENABLE_WEBSITE_CHECK": "false",
            "ENABLE_SSL_CHECK": "false",
            "INTERVAL": "300",
            "JITTER_SECONDS": "0",
        }
    )

    runs = 0
    closed = []

    class DummyCheck:
        async def run(self):
            nonlocal runs
            runs += 1

        async def close(self):
            closed.append(True)

    dummy = DummyCheck()
    app._check_instances = {"dummy": dummy}
    app._check_jobs = [dummy.run]

    await asyncio.wait_for(app.run(once=True), timeout=2.0)

    assert runs == 1
    assert closed == [True]
    assert app.http_session is None
    assert app.dns_resolver is None
