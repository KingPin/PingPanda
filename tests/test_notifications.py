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

    async def fake_slack(title, message, status, session=None, **kwargs):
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

    async def fake_slack(title, message, status, session=None, **kwargs):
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

    async def fake_slack(title, message, status, session=None, **kwargs):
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

    async def fake_slack(title, message, status, session=None, **kwargs):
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

    async def fake_slack(title, message, status, session=None, **kwargs):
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


@pytest.mark.asyncio
async def test_recovery_notification_includes_label_downtime_and_timezone(monkeypatch, tmp_path):
    now = [1000.0]
    monkeypatch.setattr("pingpanda_core.notifications.time.monotonic", lambda: now[0])

    manager, _ = _make_manager(tmp_path, alert_threshold=1)
    captured = []

    async def fake_slack(title, message, status, session=None, **kwargs):
        captured.append((title, status, kwargs))
        return True

    monkeypatch.setattr(manager, "_send_slack", fake_slack)

    await manager.notify("unreachable", "error", "Ping", "1.1.1.1")
    now[0] = 1125.0
    await manager.notify("Ping ok", "ok", "Ping", "1.1.1.1")

    assert len(captured) == 2
    rec_title, rec_status, rec_kwargs = captured[1]
    assert rec_status == "ok"
    assert "RECOVERED" in rec_title
    fields = dict(rec_kwargs["fields"])
    assert fields["Status"] == "RECOVERED"
    assert fields["Downtime"] == "2m 5s"
    # Time field includes a timezone token after HH:MM:SS (e.g. EST or UTC)
    assert len(fields["Time"].split()) >= 3


@pytest.mark.asyncio
async def test_native_card_layouts_and_asterisk_preservation(monkeypatch, tmp_path):
    workflow_url = "https://prod-01.westus.logic.azure.com/workflows/abc/triggers/manual/paths/invoke"
    manager, _ = _make_manager(
        tmp_path,
        alert_threshold=1,
        slack_webhook_url="https://hooks.slack.test/example",
        teams_webhook_url=workflow_url,
        discord_webhook_url="https://discord.test/api/webhooks/123/abc",
    )
    posted = {}

    async def fake_post(url, payload, service, headers=None, session=None):
        posted[service] = payload
        return True

    monkeypatch.setattr(manager, "_post_with_retries", fake_post)

    raw_msg = "Match failed for *.example.com"
    ok = await manager.notify(raw_msg, "error", "SSL", "*.example.com")
    assert ok is True

    # Slack attachment has structured fields + unmangled message + color
    slack_att = posted["Slack"]["attachments"][0]
    assert slack_att["color"] == "danger"
    assert slack_att["text"] == raw_msg
    assert any(f["title"] == "Target" and f["value"] == "*.example.com" for f in slack_att["fields"])

    # Teams Adaptive Card has FactSet + unmangled TextBlock
    teams_body = posted["Microsoft Teams"]["attachments"][0]["content"]["body"]
    fact_sets = [b for b in teams_body if b["type"] == "FactSet"]
    assert len(fact_sets) == 1
    assert any(b.get("text") == raw_msg for b in teams_body)

    # Discord embed has inline fields, footer, timestamp, and unmangled description
    discord_embed = posted["Discord"]["embeds"][0]
    assert discord_embed["description"] == raw_msg
    assert discord_embed["footer"] == {"text": "PingPanda"}
    assert "timestamp" in discord_embed
    assert all(f["inline"] is True for f in discord_embed["fields"])
    assert any(f["name"] == "Target" and f["value"] == "*.example.com" for f in discord_embed["fields"])


@pytest.mark.asyncio
async def test_failed_delivery_retries_and_avoids_phantom_recovery(monkeypatch, tmp_path):
    manager, _ = _make_manager(tmp_path, alert_threshold=2, alert_repeat_interval=0.0)
    results = iter([False, True])
    calls = []

    async def fake_slack(title, message, status, session=None, **kwargs):
        calls.append(status)
        return next(results)

    monkeypatch.setattr(manager, "_send_slack", fake_slack)

    # First failure below threshold -> no send.
    assert await manager.notify("down 1", "error", "Ping", "1.1.1.1") is False
    assert calls == []

    # Second failure hits threshold, webhook POST fails -> must NOT mark alerted.
    assert await manager.notify("down 2", "error", "Ping", "1.1.1.1") is False
    assert calls == ["error"]

    # If target recovers before any outage alert was delivered, no phantom RECOVERED.
    assert await manager.notify("up", "ok", "Ping", "1.1.1.1") is False
    assert calls == ["error"]

    # New outage with working webhook retries cleanly.
    results = iter([False, True])
    assert await manager.notify("down 1", "error", "Ping", "1.1.1.1") is False
    assert await manager.notify("down 2", "error", "Ping", "1.1.1.1") is False
    assert await manager.notify("down 3", "error", "Ping", "1.1.1.1") is True
    assert calls == ["error", "error", "error"]


@pytest.mark.asyncio
async def test_failed_warning_delivery_retries_on_next_cycle(monkeypatch, tmp_path):
    manager, _ = _make_manager(tmp_path, alert_threshold=2, alert_repeat_interval=0.0)
    outcomes = iter([False, True, True])
    calls = []

    async def fake_slack(title, message, status, session=None, **kwargs):
        calls.append(status)
        return next(outcomes)

    monkeypatch.setattr(manager, "_send_slack", fake_slack)

    assert await manager.notify("warn 1", "warning", "SSL", "example.com") is False
    assert await manager.notify("warn 2", "warning", "SSL", "example.com") is True
    # Third warning is now deduplicated after successful delivery.
    assert await manager.notify("warn 3", "warning", "SSL", "example.com") is False
    assert calls == ["warning", "warning"]


@pytest.mark.asyncio
async def test_legacy_teams_message_card_does_not_duplicate_text(monkeypatch, tmp_path):
    legacy_url = "https://outlook.webhook.office.com/webhookb2/abc/IncomingWebhook/def"
    manager, _ = _make_manager(
        tmp_path,
        alert_threshold=1,
        slack_webhook_url=None,
        teams_webhook_url=legacy_url,
    )
    posted = {}

    async def fake_post(url, payload, service, headers=None, session=None):
        posted[service] = payload
        return True

    monkeypatch.setattr(manager, "_post_with_retries", fake_post)

    raw_msg = "Match failed for *.example.com"
    assert await manager.notify(raw_msg, "error", "SSL", "*.example.com") is True

    payload = posted["Microsoft Teams"]
    assert payload["@type"] == "MessageCard"
    assert "text" not in payload
    assert len(payload["sections"]) == 1
    assert payload["sections"][0]["text"] == raw_msg
    assert any(
        f["name"] == "Target" and f["value"] == "*.example.com"
        for f in payload["sections"][0]["facts"]
    )


@pytest.mark.asyncio
async def test_restart_mid_outage_omits_fabricated_downtime(monkeypatch, tmp_path):
    persistence = PersistenceManager(
        logging.getLogger("pingpanda.tests.notifications"),
        base_dir=str(tmp_path),
        stats_settings=StatsPersistenceSettings(False, str(tmp_path / "unused.json")),
    )
    persistence.write_status_count("Ping_1.1.1.1", 3)

    settings = NotificationSettings(
        alert_threshold=2,
        notify_recovery=True,
        retry_attempts=1,
        retry_backoff=0,
        slack_webhook_url="https://hooks.slack.test/example",
    )
    manager = NotificationManager(
        logging.getLogger("pingpanda.tests.notifications"), persistence, settings
    )

    captured = []

    async def fake_slack(title, message, status, session=None, **kwargs):
        captured.append((title, status, kwargs))
        return True

    monkeypatch.setattr(manager, "_send_slack", fake_slack)

    assert await manager.notify("Ping ok", "ok", "Ping", "1.1.1.1") is True
    assert len(captured) == 1
    title, status, kwargs = captured[0]
    assert status == "ok"
    assert "RECOVERED" in title
    fields = dict(kwargs["fields"])
    assert "Downtime" not in fields
