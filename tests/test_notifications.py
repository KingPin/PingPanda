import asyncio
import logging
import pytest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from pingpanda_core.notifications import NotificationManager, NotificationSettings
from pingpanda_core.persistence import PersistenceManager, StatsPersistenceSettings


def _make_manager(tmp_path, **setting_overrides):
    persistence = PersistenceManager(
        logging.getLogger("pingpanda.tests.notifications"),
        base_dir=str(tmp_path),
        stats_settings=StatsPersistenceSettings(False, str(tmp_path / "unused.json")),
    )
    defaults = dict(
        alert_threshold=2,
        notify_recovery=True,
        retry_attempts=1,
        retry_backoff=0,
        slack_webhook_url="https://hooks.slack.test/example",
    )
    defaults.update(setting_overrides)
    settings = NotificationSettings(**defaults)
    manager = NotificationManager(
        logging.getLogger("pingpanda.tests.notifications"), persistence, settings
    )
    return manager, persistence


@pytest.mark.asyncio
async def test_notification_threshold_and_recovery(monkeypatch, tmp_path):
    manager, persistence = _make_manager(tmp_path)

    sent_statuses = []

    async def fake_slack(title, message, status, session=None):
        sent_statuses.append(status)
        return True

    monkeypatch.setattr(manager, "_send_slack", fake_slack)

    status_key = "DNS_example.com"
    status_path = Path(persistence.status_file_path(status_key))

    await manager.notify("down", "error", "DNS", "example.com")
    assert not sent_statuses
    counts = persistence.load_all_status_counts()
    assert counts[status_key] == 1

    await manager.notify("still down", "error", "DNS", "example.com")
    assert sent_statuses == ["error"]
    counts = persistence.load_all_status_counts()
    assert counts[status_key] == 2

    await manager.notify("recovered", "ok", "DNS", "example.com")
    assert sent_statuses[-1] == "ok"
    assert not status_path.exists()


@pytest.mark.asyncio
async def test_outage_alerts_deduplicated_until_recovery(monkeypatch, tmp_path):
    manager, _ = _make_manager(tmp_path, alert_threshold=2, alert_repeat_interval=0.0)
    sent = []

    async def fake_slack(title, message, status, session=None):
        sent.append(status)
        return True

    monkeypatch.setattr(manager, "_send_slack", fake_slack)

    for _ in range(5):
        await manager.notify("down", "error", "Ping", "1.1.1.1")
    assert sent == ["error"]

    await manager.notify("up", "ok", "Ping", "1.1.1.1")
    assert sent == ["error", "ok"]


@pytest.mark.asyncio
async def test_outage_alert_repeat_interval(monkeypatch, tmp_path):
    now = [100.0]
    monkeypatch.setattr("pingpanda_core.notifications.time.monotonic", lambda: now[0])

    manager, _ = _make_manager(tmp_path, alert_threshold=2, alert_repeat_interval=60.0)
    sent = []

    async def fake_slack(title, message, status, session=None):
        sent.append((now[0], status))
        return True

    monkeypatch.setattr(manager, "_send_slack", fake_slack)

    await manager.notify("down", "error", "Ping", "1.1.1.1")
    await manager.notify("down", "error", "Ping", "1.1.1.1")
    assert sent == [(100.0, "error")]

    now[0] = 130.0
    await manager.notify("still down", "error", "Ping", "1.1.1.1")
    assert len(sent) == 1

    now[0] = 160.0
    await manager.notify("still down", "error", "Ping", "1.1.1.1")
    assert sent == [(100.0, "error"), (160.0, "error")]


@pytest.mark.asyncio
async def test_warning_deduplicated_and_clears_silently_on_ok(monkeypatch, tmp_path):
    manager, _ = _make_manager(tmp_path, alert_threshold=3, alert_repeat_interval=0.0)
    sent = []

    async def fake_slack(title, message, status, session=None):
        sent.append(status)
        return True

    monkeypatch.setattr(manager, "_send_slack", fake_slack)

    await manager.notify("expiring soon", "warning", "SSL", "example.com")
    await manager.notify("still expiring soon", "warning", "SSL", "example.com")
    assert sent == ["warning"]

    await manager.notify("renewed", "ok", "SSL", "example.com")
    assert sent == ["warning"]

    # After returning to ok, a new warning should fire again.
    await manager.notify("expiring again", "warning", "SSL", "example.com")
    assert sent == ["warning", "warning"]


@pytest.mark.asyncio
async def test_bypass_threshold_delivers_immediately(monkeypatch, tmp_path):
    manager, _ = _make_manager(tmp_path, alert_threshold=3)
    sent = []

    async def fake_slack(title, message, status, session=None):
        sent.append(status)
        return True

    monkeypatch.setattr(manager, "_send_slack", fake_slack)

    await manager.notify(
        "flapping", "error", "Flapping", "example.com", bypass_threshold=True
    )
    await manager.notify(
        "flapping resolved", "ok", "Flapping", "example.com", bypass_threshold=True
    )
    assert sent == ["error", "ok"]


@pytest.mark.asyncio
async def test_webhook_timeout_is_retried(monkeypatch, tmp_path):
    manager, _ = _make_manager(tmp_path, retry_attempts=3, retry_backoff=0.0)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    attempts = 0

    class FailingPost:
        async def __aenter__(self):
            nonlocal attempts
            attempts += 1
            raise asyncio.TimeoutError()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_session = MagicMock()
    fake_session.post = MagicMock(return_value=FailingPost())

    ok = await manager._attempt_post_with_tenacity(
        fake_session, "https://hooks.slack.test/example", {"text": "hi"}, "Slack", None
    )
    assert ok is False
    assert attempts == 3


@pytest.mark.asyncio
async def test_teams_auto_detects_workflow_and_legacy_urls(monkeypatch, tmp_path):
    captured = []

    async def fake_post(url, payload, service, headers=None, session=None):
        captured.append((url, payload))
        return True

    workflow_url = "https://prod-01.westus.logic.azure.com/workflows/abc/triggers/manual/paths/invoke"
    legacy_url = "https://outlook.webhook.office.com/webhookb2/abc/IncomingWebhook/def"

    wf_manager, _ = _make_manager(
        tmp_path, slack_webhook_url=None, teams_webhook_url=workflow_url
    )
    monkeypatch.setattr(wf_manager, "_post_with_retries", fake_post)
    await wf_manager._send_teams("Title", "*Body*", "warning")

    legacy_manager, _ = _make_manager(
        tmp_path, slack_webhook_url=None, teams_webhook_url=legacy_url
    )
    monkeypatch.setattr(legacy_manager, "_post_with_retries", fake_post)
    await legacy_manager._send_teams("Title", "*Body*", "error")

    wf_payload = captured[0][1]
    assert wf_payload["type"] == "message"
    assert wf_payload["attachments"][0]["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert wf_payload["attachments"][0]["content"]["body"][0]["color"] == "Warning"

    legacy_payload = captured[1][1]
    assert legacy_payload["@type"] == "MessageCard"
    assert legacy_payload["themeColor"] == "FF0000"
