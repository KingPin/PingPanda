"""Notification handling for PingPanda."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import aiohttp
from tenacity import (
    AsyncRetrying,
    before_sleep_log,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from .persistence import PersistenceManager
from .stats import format_duration


@dataclass
class NotificationSettings:
    alert_threshold: int
    notify_recovery: bool
    retry_attempts: int
    retry_backoff: float
    slack_webhook_url: Optional[str] = None
    teams_webhook_url: Optional[str] = None
    discord_webhook_url: Optional[str] = None
    slack_channel: Optional[str] = None
    slack_username: Optional[str] = "PingPanda"
    slack_icon_emoji: Optional[str] = None
    discord_username: Optional[str] = "PingPanda"
    discord_avatar_url: Optional[str] = None
    alert_repeat_interval: float = 0.0


class NotificationManager:
    """Manage notification throttling and webhook delivery."""

    def __init__(
        self,
        logger: logging.Logger,
        persistence: PersistenceManager,
        settings: NotificationSettings,
    ):
        self.logger = logger
        self.settings = settings
        self.persistence = persistence
        self.status_dir = persistence.status_dir
        # Seed from disk so alert thresholds survive a container restart.
        self._failure_counts: Dict[str, int] = persistence.load_all_status_counts()
        self._alerted_keys: Set[str] = {
            k
            for k, count in self._failure_counts.items()
            if count >= settings.alert_threshold and count > 0
        }
        now = time.monotonic()
        self._last_alert_time: Dict[str, float] = {k: now for k in self._alerted_keys}
        self._outage_started_at: Dict[str, float] = {k: now for k in self._alerted_keys}
        self._warned_keys: Set[str] = set()
        self._last_warning_time: Dict[str, float] = {}
        self._hostname = socket.gethostname()

    async def notify(
        self,
        message: str,
        status: str,
        check_type: str,
        target: str,
        session: Optional[aiohttp.ClientSession] = None,
        bypass_threshold: bool = False,
    ) -> bool:
        status_key = self._status_key(check_type, target)
        is_recovery = (
            status == "ok"
            and not bypass_threshold
            and self._was_alerted(status_key)
        )
        started_at = self._outage_started_at.get(status_key) if is_recovery else None

        if not bypass_threshold and not self._should_notify(check_type, target, status):
            return False

        downtime_seconds: Optional[float] = None
        if is_recovery and started_at is not None:
            downtime_seconds = max(0.0, time.monotonic() - started_at)

        if is_recovery:
            self.logger.info(
                "RECOVERY: %s check for %s is back to normal", check_type, target
            )

        hostname = self._hostname
        now_dt = datetime.now().astimezone()
        formatted_time = now_dt.strftime("%Y-%m-%d %H:%M:%S %Z").strip()
        timestamp_iso = now_dt.astimezone(timezone.utc).isoformat()
        if status == "ok":
            emoji = "✅"
        elif status == "warning":
            emoji = "⚠️"
        else:
            emoji = "🔴"

        display_status = "RECOVERED" if is_recovery else status.upper()
        title = (
            f"PingPanda: {emoji} RECOVERED — {check_type} check for {target}"
            if is_recovery
            else f"PingPanda: {emoji} {check_type} check for {target}"
        )

        fields: List[Tuple[str, str]] = [
            ("Host", hostname),
            ("Check", check_type),
            ("Target", target),
            ("Status", display_status),
            ("Time", formatted_time),
        ]
        if is_recovery and downtime_seconds is not None:
            fields.append(("Downtime", format_duration(downtime_seconds)))

        lines = [f"*{k}:* {v}" for k, v in fields]
        lines.append(f"*Message:* {message}")
        formatted_message = "\n".join(lines)

        tasks = []
        channels = []
        if self.settings.slack_webhook_url:
            tasks.append(
                self._send_slack(
                    title,
                    formatted_message,
                    status,
                    session,
                    fields=fields,
                    detail_message=message,
                    timestamp_iso=timestamp_iso,
                )
            )
            channels.append("Slack")

        if self.settings.teams_webhook_url:
            tasks.append(
                self._send_teams(
                    title,
                    formatted_message,
                    status,
                    session,
                    fields=fields,
                    detail_message=message,
                    timestamp_iso=timestamp_iso,
                )
            )
            channels.append("Teams")

        if self.settings.discord_webhook_url:
            tasks.append(
                self._send_discord(
                    title,
                    formatted_message,
                    status,
                    session,
                    fields=fields,
                    detail_message=message,
                    timestamp_iso=timestamp_iso,
                )
            )
            channels.append("Discord")

        if not tasks:
            self.logger.debug("Notification suppressed; no webhook endpoints configured")
            return False

        results = await asyncio.gather(*tasks, return_exceptions=True)

        for idx, result in enumerate(results):
            if isinstance(result, Exception):
                self.logger.error(
                    "Notification to %s failed: %r", channels[idx], result
                )

        return all(result is True for result in results)

    def _status_key(self, check_type: str, target: str) -> str:
        return f"{check_type}_{target}"

    def _was_alerted(self, status_key: str) -> bool:
        return status_key in self._alerted_keys or (
            self.settings.alert_threshold > 0
            and self._failure_counts.get(status_key, 0) >= self.settings.alert_threshold
        )

    def _should_notify(self, check_type: str, target: str, status: str) -> bool:
        status_key = self._status_key(check_type, target)

        if status == "error":
            self._warned_keys.discard(status_key)
            self._last_warning_time.pop(status_key, None)

            failure_count = self._failure_counts.get(status_key, 0) + 1
            self._failure_counts[status_key] = failure_count
            self.persistence.write_status_count(status_key, failure_count)
            if failure_count < max(1, self.settings.alert_threshold):
                return False

            now = time.monotonic()
            if status_key not in self._alerted_keys:
                self._alerted_keys.add(status_key)
                self._last_alert_time[status_key] = now
                self._outage_started_at[status_key] = now
                return True

            if (
                self.settings.alert_repeat_interval > 0
                and (now - self._last_alert_time.get(status_key, 0.0))
                >= self.settings.alert_repeat_interval
            ):
                self._last_alert_time[status_key] = now
                return True

            return False

        if status == "warning":
            self._failure_counts[status_key] = 0
            self._alerted_keys.discard(status_key)
            self._last_alert_time.pop(status_key, None)
            self._outage_started_at.pop(status_key, None)
            self.persistence.clear_status(status_key)

            now = time.monotonic()
            if status_key not in self._warned_keys:
                self._warned_keys.add(status_key)
                self._last_warning_time[status_key] = now
                return True

            if (
                self.settings.alert_repeat_interval > 0
                and (now - self._last_warning_time.get(status_key, 0.0))
                >= self.settings.alert_repeat_interval
            ):
                self._last_warning_time[status_key] = now
                return True

            return False

        if status == "ok":
            was_alerted = self._was_alerted(status_key)
            should_notify = self.settings.notify_recovery and was_alerted
            self._failure_counts[status_key] = 0
            self._alerted_keys.discard(status_key)
            self._last_alert_time.pop(status_key, None)
            self._outage_started_at.pop(status_key, None)
            self._warned_keys.discard(status_key)
            self._last_warning_time.pop(status_key, None)
            self.persistence.clear_status(status_key)
            return should_notify

        return False

    async def _send_slack(
        self,
        title: str,
        message: str,
        status: str,
        session: Optional[aiohttp.ClientSession] = None,
        *,
        fields: Optional[List[Tuple[str, str]]] = None,
        detail_message: Optional[str] = None,
        timestamp_iso: Optional[str] = None,
    ) -> bool:
        if status == "ok":
            color = "good"
        elif status == "warning":
            color = "warning"
        else:
            color = "danger"
        attachment: Dict[str, Any] = {
            "color": color,
            "text": (detail_message if detail_message is not None else message) if fields else message,
            "footer": "PingPanda",
            "ts": int(datetime.now().timestamp()),
        }
        if fields:
            attachment["fields"] = [
                {"title": k, "value": v, "short": True} for k, v in fields
            ]
        payload: Dict[str, Any] = {
            "text": title,
            "attachments": [attachment],
        }

        if self.settings.slack_channel:
            payload["channel"] = self.settings.slack_channel
        if self.settings.slack_username:
            payload["username"] = self.settings.slack_username
        if self.settings.slack_icon_emoji:
            payload["icon_emoji"] = self.settings.slack_icon_emoji

        return await self._post_with_retries(
            self.settings.slack_webhook_url,
            payload,
            "Slack",
            session=session,
        )

    @staticmethod
    def _is_teams_workflow_url(url: Optional[str]) -> bool:
        if not url:
            return False
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return (
            host.endswith("logic.azure.com")
            or host.endswith("powerplatform.com")
            or "/workflows/" in (parsed.path or "").lower()
        )

    async def _send_teams(
        self,
        title: str,
        message: str,
        status: str,
        session: Optional[aiohttp.ClientSession] = None,
        *,
        fields: Optional[List[Tuple[str, str]]] = None,
        detail_message: Optional[str] = None,
        timestamp_iso: Optional[str] = None,
    ) -> bool:
        if self._is_teams_workflow_url(self.settings.teams_webhook_url):
            if status == "ok":
                text_color = "Good"
            elif status == "warning":
                text_color = "Warning"
            else:
                text_color = "Attention"
            body: List[Dict[str, Any]] = [
                {
                    "type": "TextBlock",
                    "text": title,
                    "weight": "Bolder",
                    "size": "Medium",
                    "color": text_color,
                    "wrap": True,
                }
            ]
            if fields:
                body.append(
                    {
                        "type": "FactSet",
                        "facts": [{"title": k, "value": v} for k, v in fields],
                    }
                )
                body.append(
                    {
                        "type": "TextBlock",
                        "text": detail_message if detail_message is not None else message,
                        "wrap": True,
                    }
                )
            else:
                body.append(
                    {
                        "type": "TextBlock",
                        "text": message.replace("*", ""),
                        "wrap": True,
                    }
                )
            payload: Dict[str, Any] = {
                "type": "message",
                "attachments": [
                    {
                        "contentType": "application/vnd.microsoft.card.adaptive",
                        "content": {
                            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                            "type": "AdaptiveCard",
                            "version": "1.4",
                            "body": body,
                        },
                    }
                ],
            }
        else:
            if status == "ok":
                color = "00FF00"
            elif status == "warning":
                color = "FFA500"
            else:
                color = "FF0000"
            text_body = (
                (detail_message if detail_message is not None else message)
                if fields
                else message.replace("*", "")
            )
            payload = {
                "@type": "MessageCard",
                "@context": "http://schema.org/extensions",
                "themeColor": color,
                "summary": title,
                "title": title,
                "text": text_body,
            }
            if fields:
                payload["sections"] = [
                    {
                        "facts": [{"name": k, "value": v} for k, v in fields],
                        "text": detail_message if detail_message is not None else message,
                    }
                ]

        return await self._post_with_retries(
            self.settings.teams_webhook_url,
            payload,
            "Microsoft Teams",
            session=session,
        )

    async def _send_discord(
        self,
        title: str,
        message: str,
        status: str,
        session: Optional[aiohttp.ClientSession] = None,
        *,
        fields: Optional[List[Tuple[str, str]]] = None,
        detail_message: Optional[str] = None,
        timestamp_iso: Optional[str] = None,
    ) -> bool:
        if status == "ok":
            color = 65280
        elif status == "warning":
            color = 16753920
        else:
            color = 16711680
        embed: Dict[str, Any] = {
            "title": title,
            "description": (
                detail_message if detail_message is not None else message
            )
            if fields is not None
            else message,
            "color": color,
            "footer": {"text": "PingPanda"},
        }
        if fields:
            embed["fields"] = [
                {"name": k, "value": v, "inline": True} for k, v in fields
            ]
        if timestamp_iso:
            embed["timestamp"] = timestamp_iso

        payload: Dict[str, Any] = {"embeds": [embed]}

        if self.settings.discord_username:
            payload["username"] = self.settings.discord_username
        if self.settings.discord_avatar_url:
            payload["avatar_url"] = self.settings.discord_avatar_url

        return await self._post_with_retries(
            self.settings.discord_webhook_url,
            payload,
            "Discord",
            session=session,
        )

    async def _post_with_retries(
        self,
        url: Optional[str],
        payload: Dict[str, Any],
        service: str,
        headers: Optional[Dict[str, str]] = None,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> bool:
        if not url:
            return False

        # Use provided session or create a temporary one
        if session:
            return await self._attempt_post_with_tenacity(session, url, payload, service, headers)
        
        async with aiohttp.ClientSession() as local_session:
            return await self._attempt_post_with_tenacity(local_session, url, payload, service, headers)

    async def _attempt_post_with_tenacity(
        self,
        session: aiohttp.ClientSession,
        url: str,
        payload: Dict[str, Any],
        service: str,
        headers: Optional[Dict[str, str]],
    ) -> bool:
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self.settings.retry_attempts),
                wait=wait_exponential(multiplier=self.settings.retry_backoff, min=1, max=10),
                retry=retry_if_exception_type((aiohttp.ClientError, asyncio.TimeoutError)),
                before_sleep=before_sleep_log(self.logger, logging.WARNING),
                reraise=True,
            ):
                with attempt:
                    async with session.post(url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as response:
                        if response.status < 400:
                            return True

                        text = await response.text()
                        self.logger.warning(
                            "%s webhook returned status %s: %s",
                            service,
                            response.status,
                            text[:500],
                        )
                        # Don't retry on 4xx errors (client error), only network errors or 5xx (if we wanted)
                        # Currently only retrying on ClientError/TimeoutError (network issues)
                        return False
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            self.logger.error(
                "Failed to send %s notification after %s attempts: %s",
                service,
                self.settings.retry_attempts,
                exc or type(exc).__name__,
            )
            return False
        except Exception as exc:
            self.logger.error("Unexpected error sending %s notification: %s", service, exc)
            return False
