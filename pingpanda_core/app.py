"""Application orchestration for PingPanda."""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
import random
import asyncio
from datetime import datetime
from importlib import import_module
from logging.handlers import RotatingFileHandler
from typing import Any, Callable, Dict, List, Optional, Set, Union

import aiohttp
import aiodns

from .checks import DNSCheck, PingCheck, SSLCheck, WebsiteCheck  # noqa: F401 — ensure checks register
from .registry import CheckDependencies, _CHECK_REGISTRY
from .notifications import NotificationManager, NotificationSettings
from .persistence import PersistenceManager, StatsPersistenceSettings
from .stats import StatsManager, StatsSettings
from .backoff import FailureTracker


class NormalizedConfig(dict):
    """Dictionary wrapper that normalizes configuration keys and supports aliases."""

    _ALIASES: Dict[str, str] = {
        "summary_interval": "summary_interval_seconds",
        "summary_interval_seconds": "summary_interval_seconds",
        "enable_stats_logging": "store_stats_log",
        "store_stats_log": "store_stats_log",
        "stats_log_size": "stats_log_max_size",
        "log_rotation_size": "stats_log_max_size",
        "stats_log_max_size": "stats_log_max_size",
        "flapping_threshold": "flap_threshold",
        "flap_threshold": "flap_threshold",
        "flapping_window": "flap_window_seconds",
        "flap_window_seconds": "flap_window_seconds",
        "check_website": "check_website",
    }

    def __init__(self, initial: Optional[Dict[str, Any]] = None):
        super().__init__()
        self._original = dict(initial) if initial else {}
        if initial:
            for key, value in initial.items():
                super().__setitem__(self._canonical_key(key), value)

    def _canonical_key(self, key: Union[str, Any]) -> str:
        key_str = str(key)
        lowered = key_str.lower()
        return self._ALIASES.get(lowered, lowered)

    def __setitem__(self, key: Union[str, Any], value: Any) -> None:
        super().__setitem__(self._canonical_key(key), value)

    def __getitem__(self, key: Union[str, Any]) -> Any:
        return super().__getitem__(self._canonical_key(key))

    def get(self, key: Union[str, Any], default: Any = None) -> Any:
        return super().get(self._canonical_key(key), default)

    def __contains__(self, key: object) -> bool:
        return super().__contains__(self._canonical_key(key))

    @property
    def original(self) -> Dict[str, Any]:
        return dict(self._original)


_PROMETHEUS_NOT_LOADED: object = object()


class PingPanda:
    """PingPanda orchestration layer coordinating checks, notifications, and stats."""

    # Sentinel distinguishes "not tried yet" from "tried and unavailable" (None).
    _prometheus_exports: Any = _PROMETHEUS_NOT_LOADED

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = NormalizedConfig(config or {})
        self.logger = logging.getLogger("pingpanda")
        self._setup_logging()
        self._load_config()
        self._prometheus_server_started: bool = False
        self._setup_prometheus()
        self._initialize_components()
        self.logger.info(
            "PingPanda initialized at %s",
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        
        # Async resources
        self.http_session: Optional[aiohttp.ClientSession] = None
        self.dns_resolver: Optional[aiodns.DNSResolver] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._last_stats_save: float = time.monotonic()

    @staticmethod
    def _safe_path(base_dir: str, requested: str) -> str:
        """Resolve *requested* and assert it stays under *base_dir*."""
        resolved = os.path.realpath(requested)
        base = os.path.realpath(base_dir)
        if not resolved.startswith(base + os.sep) and resolved != base:
            raise ValueError(
                f"Configured path '{requested}' resolves to '{resolved}' "
                f"which is outside the expected base directory '{base}'"
            )
        return resolved

    @staticmethod
    def _parse_bool(value: Any, default: bool = False) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return bool(default)
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value).strip().lower() in {"true", "1", "yes", "on"}

    def _setup_logging(self) -> None:
        verbose = self._parse_bool(self.config.get("verbose"), False)
        log_level = getattr(logging, str(self.config.get("log_level", "INFO")).upper(), logging.INFO)
        if verbose and log_level > logging.DEBUG:
            log_level = logging.DEBUG
        log_dir = os.path.realpath(str(self.config.get("log_dir", "./logs")))
        log_file = os.path.join(log_dir, os.path.basename(str(self.config.get("log_file", "pingpanda.log"))))
        max_log_size = int(self.config.get("max_log_size", 1048576))
        log_backup_count = int(self.config.get("log_backup_count", 5))

        self.logger.setLevel(log_level)

        # Clear any handlers left from an earlier PingPanda() instance so
        # repeated instantiation doesn't duplicate log lines or leak handles.
        for existing in list(self.logger.handlers):
            self.logger.removeHandler(existing)
            try:
                existing.close()
            except OSError:
                pass

        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")

        self.log_to_terminal = self._parse_bool(self.config.get("log_to_terminal"), True)
        if self.log_to_terminal:
            console_handler = logging.StreamHandler(sys.stdout)
            console_handler.setFormatter(formatter)
            self.logger.addHandler(console_handler)

        if self._parse_bool(self.config.get("log_to_file"), True):
            try:
                os.makedirs(log_dir, exist_ok=True)
                file_handler = RotatingFileHandler(log_file, maxBytes=max_log_size, backupCount=log_backup_count)
                file_handler.setFormatter(formatter)
                self.logger.addHandler(file_handler)
            except OSError as exc:
                # Fall back to terminal-only logging; don't crash before any output.
                self.logger.warning("Cannot create log file at %s: %s — logging to terminal only.", log_file, exc)

        self.log_dir = log_dir
        self.log_file = log_file

    def _load_config(self) -> None:
        def get_bool(key: str, default: bool = False) -> bool:
            return self._parse_bool(self.config.get(key, default), default)

        def get_int(key: str, default: int) -> int:
            value = self.config.get(key, default)
            try:
                return int(value)
            except (TypeError, ValueError):
                return int(default)

        def get_float(key: str, default: float) -> float:
            value = self.config.get(key, default)
            try:
                return float(value)
            except (TypeError, ValueError):
                return float(default)

        def get_list(key: str, default: str = "") -> List[str]:
            raw_value = self.config.get(key, default)
            if raw_value is None:
                return []
            if isinstance(raw_value, (list, tuple)):
                return [str(item).strip() for item in raw_value if str(item).strip()]
            return [item.strip() for item in str(raw_value).split(",") if item.strip()]

        self.interval = max(1, get_int("interval", 15))
        self.verbose = get_bool("verbose", False)
        self.retry_count = max(1, get_int("retry_count", 3))
        self.jitter_seconds = max(0.0, get_float("jitter_seconds", 5.0))
        parsed_codes: List[int] = []
        for raw_code in str(self.config.get("success_http_codes", "200")).split(","):
            token = raw_code.strip()
            if not token:
                continue
            try:
                parsed_codes.append(int(token))
            except ValueError:
                self.logger.warning(
                    "Invalid HTTP status code '%s' in SUCCESS_HTTP_CODES; skipping.",
                    token,
                )
        self.success_http_codes = parsed_codes or [200]
        self.alert_threshold = max(1, get_int("alert_threshold", 3))
        self.domains = get_list("domains", "google.com")
        self.ping_ips = get_list("ping_ips", "1.1.1.1")
        websites_config = self.config.get("check_website")
        self.websites = get_list("check_website") if websites_config else []
        self.enable_website_check = get_bool("enable_website_check", False)
        self.ssl_check_domains = get_list("ssl_check_domains", "google.com")
        self.enable_ssl_check = get_bool("enable_ssl_check", False)
        self.enable_ping = get_bool("enable_ping", True)
        self.enable_dns = get_bool("enable_dns", True)
        self.ssl_warn_days = get_int("ssl_warn_days", 30)
        self.ssl_critical_days = get_int("ssl_critical_days", 7)
        self.notify_recovery = get_bool("notify_recovery", True)

        self.show_only_success = get_bool("show_only_success", False)
        self.show_only_failure = get_bool("show_only_failure", False)

        self.enable_advanced_stats = get_bool("enable_advanced_stats", False)
        self.summary_interval = max(0, get_int("summary_interval_seconds", 0))
        self.store_stats_log = get_bool("store_stats_log", False)
        self.stats_log_format = str(self.config.get("stats_log_format", "csv")).lower()
        self.stats_log_max_size = get_int("stats_log_max_size", 1048576)
        self.stats_log_backup_count = get_int("stats_log_backup_count", 5)
        self.persist_stats = get_bool("persist_stats", False)
        self.flap_threshold = get_int("flap_threshold", 5)
        self.flap_window_seconds = get_int("flap_window_seconds", 300)
        log_dir = self.log_dir
        _default_stats_log = os.path.join(log_dir, "pingpanda_stats.csv")
        _default_stats_persist = os.path.join(log_dir, "pingpanda_stats.json")
        try:
            self.stats_log_file = self._safe_path(
                log_dir, str(self.config.get("stats_log_file", _default_stats_log))
            )
            self.stats_persistence_file = self._safe_path(
                log_dir, str(self.config.get("stats_persistence_file", _default_stats_persist))
            )
        except ValueError as exc:
            self.logger.warning("Unsafe stats file path rejected, using defaults: %s", exc)
            self.stats_log_file = _default_stats_log
            self.stats_persistence_file = _default_stats_persist

        self.slack_webhook_url = self.config.get("slack_webhook_url")
        self.teams_webhook_url = self.config.get("teams_webhook_url")
        self.discord_webhook_url = self.config.get("discord_webhook_url")
        self.slack_channel = self.config.get("slack_channel")
        self.slack_username = self.config.get("slack_username", "PingPanda")
        self.slack_icon_emoji = self.config.get("slack_icon_emoji")
        self.discord_username = self.config.get("discord_username", "PingPanda")
        self.discord_avatar_url = self.config.get("discord_avatar_url")
        self.notification_retry_attempts = max(1, get_int("notification_retry_attempts", 3))
        self.notification_retry_backoff = max(0.0, get_float("notification_retry_backoff_seconds", 1.0))
        self.alert_repeat_interval = max(0.0, get_float("alert_repeat_interval_seconds", 0.0))

        self.enable_prometheus = get_bool("enable_prometheus", False)
        self.prometheus_port = get_int("prometheus_port", 9090)
        self.prometheus_bind_address = str(self.config.get("prometheus_bind_address", "127.0.0.1"))

        self.enable_adaptive_backoff = get_bool("enable_adaptive_backoff", True)
        self.backoff_min_seconds = max(1.0, get_float("backoff_min_seconds", 10.0))
        self.backoff_max_seconds = get_float("backoff_max_seconds", 300.0)
        self.circuit_breaker_threshold = max(1, get_int("circuit_breaker_threshold", 5))
        self.circuit_breaker_cooldown = max(10.0, get_float("circuit_breaker_cooldown_seconds", 60.0))

        # Validate configuration
        self._validate_config()

    def _validate_config(self) -> None:
        """Validate configuration for conflicts and invalid combinations."""
        # Check for mutually exclusive filter options
        if self.show_only_success and self.show_only_failure:
            self.logger.warning(
                "Both SHOW_ONLY_SUCCESS and SHOW_ONLY_FAILURE are enabled. "
                "This will suppress all output. Disabling both filters."
            )
            self.show_only_success = False
            self.show_only_failure = False

        # Validate SSL check configuration
        if self.enable_ssl_check and not self.ssl_check_domains:
            self.logger.warning(
                "ENABLE_SSL_CHECK is true but no SSL_CHECK_DOMAINS specified. "
                "SSL checks will be disabled."
            )
            self.enable_ssl_check = False

        # Validate website check configuration
        if self.enable_website_check and not self.websites:
            self.logger.warning(
                "ENABLE_WEBSITE_CHECK is true but no CHECK_WEBSITE URLs specified. "
                "Website checks will be disabled."
            )
            self.enable_website_check = False

        # Validate stats log format
        if self.stats_log_format not in ("csv", "json"):
            self.logger.warning(
                "Invalid STATS_LOG_FORMAT '%s'. Must be 'csv' or 'json'. Defaulting to 'csv'.",
                self.stats_log_format
            )
            self.stats_log_format = "csv"

        # Validate SSL warning/critical day thresholds
        if self.ssl_critical_days > self.ssl_warn_days:
            self.logger.warning(
                "SSL_CRITICAL_DAYS (%s) is greater than SSL_WARN_DAYS (%s). "
                "Setting critical threshold to equal warn threshold.",
                self.ssl_critical_days,
                self.ssl_warn_days,
            )
            self.ssl_critical_days = self.ssl_warn_days

        # Validate backoff configuration
        if self.backoff_max_seconds < self.backoff_min_seconds:
            self.logger.warning(
                "BACKOFF_MAX_SECONDS (%s) is less than BACKOFF_MIN_SECONDS (%s). "
                "Setting max to equal min.",
                self.backoff_max_seconds,
                self.backoff_min_seconds
            )
            self.backoff_max_seconds = self.backoff_min_seconds

    def _setup_prometheus(self) -> None:
        if not self.enable_prometheus:
            return

        exports = self._ensure_prometheus()
        if not exports:
            self.logger.warning(
                "Prometheus metrics requested but prometheus_client is not installed; disabling metrics."
            )
            self.enable_prometheus = False
            return

        counter = exports["Counter"]
        gauge = exports["Gauge"]
        summary = exports["Summary"]
        registry_cls = exports["CollectorRegistry"]
        self.prometheus_registry = registry_cls()

        self.dns_status = gauge(
            "pingpanda_dns_status", "DNS resolution status", ["domain"], registry=self.prometheus_registry
        )
        self.ping_status = gauge(
            "pingpanda_ping_status", "Ping status", ["target"], registry=self.prometheus_registry
        )
        self.website_status = gauge(
            "pingpanda_website_status", "Website check status", ["url"], registry=self.prometheus_registry
        )
        self.ssl_status = gauge(
            "pingpanda_ssl_status", "SSL certificate status", ["domain"], registry=self.prometheus_registry
        )

        self.dns_response_time = summary(
            "pingpanda_dns_response_seconds", "DNS resolution time", ["domain"], registry=self.prometheus_registry
        )
        self.ping_response_time = summary(
            "pingpanda_ping_response_seconds", "Ping response time", ["target"], registry=self.prometheus_registry
        )
        self.website_response_time = summary(
            "pingpanda_website_response_seconds", "Website response time", ["url"], registry=self.prometheus_registry
        )

        self.ssl_days_remaining = gauge(
            "pingpanda_ssl_days_remaining", "Days until SSL certificate expiry", ["domain"], registry=self.prometheus_registry
        )

        self.dns_errors = counter(
            "pingpanda_dns_errors_total", "Total DNS resolution errors", ["domain"], registry=self.prometheus_registry
        )
        self.ping_errors = counter(
            "pingpanda_ping_errors_total", "Total ping errors", ["target"], registry=self.prometheus_registry
        )
        self.website_errors = counter(
            "pingpanda_website_errors_total", "Total website check errors", ["url"], registry=self.prometheus_registry
        )
        self.ssl_errors = counter(
            "pingpanda_ssl_errors_total", "Total SSL check errors", ["domain"], registry=self.prometheus_registry
        )

        self._prometheus_server_started = False

    def _start_prometheus_server(self) -> None:
        if not self.enable_prometheus or self._prometheus_server_started:
            return

        exports = self._ensure_prometheus()
        if not exports:
            return

        exports["start_http_server"](
            self.prometheus_port,
            addr=self.prometheus_bind_address,
            registry=self.prometheus_registry,
        )
        self._prometheus_server_started = True
        self.logger.info(
            "Prometheus metrics server started on %s:%s",
            self.prometheus_bind_address,
            self.prometheus_port,
        )

    @classmethod
    def _ensure_prometheus(cls) -> Optional[Dict[str, Any]]:
        if cls._prometheus_exports is not _PROMETHEUS_NOT_LOADED:
            return cls._prometheus_exports

        try:
            module = import_module("prometheus_client")
        except ImportError:
            cls._prometheus_exports = None  # type: ignore[assignment]
            return None

        cls._prometheus_exports = {
            "CollectorRegistry": getattr(module, "CollectorRegistry"),
            "Counter": getattr(module, "Counter"),
            "Gauge": getattr(module, "Gauge"),
            "Summary": getattr(module, "Summary"),
            "start_http_server": getattr(module, "start_http_server"),
        }
        return cls._prometheus_exports

    def _initialize_components(self) -> None:
        stats_persistence_settings = StatsPersistenceSettings(
            enabled=self.enable_advanced_stats and self.persist_stats,
            file_path=self.stats_persistence_file,
        )
        status_dir_override = self.config.get("status_dir")
        status_dir: Optional[str] = None
        if status_dir_override:
            try:
                status_dir = self._safe_path(self.log_dir, str(status_dir_override))
            except ValueError as exc:
                self.logger.warning("Unsafe STATUS_DIR rejected, using default: %s", exc)
                status_dir = None
        self.persistence = PersistenceManager(
            self.logger,
            base_dir=self.log_dir,
            stats_settings=stats_persistence_settings,
            status_dir=status_dir,
        )

        self._filter_log_tracker: Set[str] = set()

        notification_settings = NotificationSettings(
            alert_threshold=self.alert_threshold,
            notify_recovery=self.notify_recovery,
            retry_attempts=self.notification_retry_attempts,
            retry_backoff=self.notification_retry_backoff,
            slack_webhook_url=self.slack_webhook_url,
            teams_webhook_url=self.teams_webhook_url,
            discord_webhook_url=self.discord_webhook_url,
            slack_channel=self.slack_channel,
            slack_username=self.slack_username,
            slack_icon_emoji=self.slack_icon_emoji,
            discord_username=self.discord_username,
            discord_avatar_url=self.discord_avatar_url,
            alert_repeat_interval=self.alert_repeat_interval,
        )
        self.notifier = NotificationManager(self.logger, self.persistence, notification_settings)

        if self.enable_advanced_stats:
            stats_settings = StatsSettings(
                enable=True,
                summary_interval=self.summary_interval,
                log_enabled=self.store_stats_log,
                log_file=self.stats_log_file,
                log_format=self.stats_log_format,
                log_max_size=self.stats_log_max_size,
                log_backup_count=self.stats_log_backup_count,
                persist=self.persist_stats,
                flap_threshold=self.flap_threshold,
                flap_window_seconds=self.flap_window_seconds,
            )
            self.stats_manager = StatsManager(self.logger, stats_settings, persistence=self.persistence)
            self.stats_manager.load()
            self.stats_logger = self.stats_manager.stats_logger
            self.target_stats = self.stats_manager.target_stats
        else:
            self.stats_manager = None
            self.stats_logger = None
            self.target_stats: Dict[str, Any] = {}

        self.last_summary_time: Optional[datetime] = datetime.now() if self.enable_advanced_stats else None

        self.failure_tracker = FailureTracker(
            enable_backoff=self.enable_adaptive_backoff,
            min_backoff_seconds=self.backoff_min_seconds,
            max_backoff_seconds=self.backoff_max_seconds,
            circuit_threshold=self.circuit_breaker_threshold,
            circuit_cooldown_seconds=self.circuit_breaker_cooldown,
            logger=self.logger,
        )

        self._check_deps = CheckDependencies(app=self, stats=self.stats_manager)
        self._build_check_jobs()

    def _build_check_jobs(self) -> None:
        # Instantiate every registered check type. Each check's run() method
        # handles its own enabled/target guards, so no per-type conditionals here.
        self._check_instances = {
            name: cls(self._check_deps) for name, cls in _CHECK_REGISTRY.items()
        }
        self._check_jobs: List[Callable[[], Any]] = [
            instance.run for instance in self._check_instances.values()
        ]

    async def send_notification(
        self,
        message: str,
        status: str,
        check_type: str,
        target: str,
        bypass_threshold: bool = False,
    ) -> bool:
        return await self.notifier.notify(
            message,
            status=status,
            check_type=check_type,
            target=target,
            session=self.http_session,
            bypass_threshold=bypass_threshold,
        )

    async def test_notifications(self) -> bool:
        if not (
            self.slack_webhook_url
            or self.teams_webhook_url
            or self.discord_webhook_url
        ):
            self.logger.warning("No notification webhooks configured; nothing to test.")
            return False

        async with aiohttp.ClientSession() as session:
            return await self.notifier.notify(
                "Test notification from PingPanda",
                status="ok",
                check_type="Test",
                target="webhook",
                session=session,
                bypass_threshold=True,
            )

    def _log_filter_notice(self, key: str, message: str, level: int = logging.INFO) -> None:
        if key not in self._filter_log_tracker:
            self.logger.log(level, message)
            self._filter_log_tracker.add(key)

    def _should_log_result(self, is_success: bool) -> bool:
        if not self.show_only_success and not self.show_only_failure:
            return True

        if self.show_only_success and self.show_only_failure:
            self._log_filter_notice(
                "conflicting",
                "Filtering disabled output: both SHOW_ONLY_SUCCESS and SHOW_ONLY_FAILURE are enabled.",
                level=logging.WARNING,
            )
            return False

        if self.show_only_success:
            if is_success:
                return True
            self._log_filter_notice(
                "hide_failure",
                "Filtering active (SHOW_ONLY_SUCCESS=true); suppressing failed results.",
            )
            return False

        if self.show_only_failure:
            if not is_success:
                return True
            self._log_filter_notice(
                "hide_success",
                "Filtering active (SHOW_ONLY_FAILURE=true); suppressing successful results.",
            )
            return False

        return True

    def _output_stats_summary(self) -> None:
        if not self.stats_manager:
            return
        self.stats_manager.output_summary()

    def _maybe_output_summary(self) -> None:
        if not self.stats_manager or self.summary_interval <= 0:
            return

        now = datetime.now()
        if self.last_summary_time is None or (now - self.last_summary_time).total_seconds() >= self.summary_interval:
            self.stats_manager.output_summary()
            self.last_summary_time = now

    def _maybe_save_stats(self) -> None:
        if not self.stats_manager or not self.persist_stats:
            return

        save_interval = self.summary_interval if self.summary_interval > 0 else 60
        now = time.monotonic()
        if (now - self._last_stats_save) >= save_interval:
            self.stats_manager.save()
            self._last_stats_save = now

    def output_status_summary(self) -> None:
        # Only print directly when INFO logging is suppressed so the banner
        # is never duplicated on the terminal.
        if self.log_to_terminal and not self.logger.isEnabledFor(logging.INFO):
            print("=== PingPanda Status Summary ===", flush=True)
            print(f"Running with interval: {self.interval}s", flush=True)
        self.logger.info("=== PingPanda Status Summary ===")
        self.logger.info("Running with interval: %s seconds", self.interval)

        checks: List[str] = []
        if self.enable_dns:
            checks.append(f"DNS Resolution (domains: {', '.join(self.domains)})")
        if self.enable_ping:
            checks.append(f"Ping (targets: {', '.join(self.ping_ips)})")
        if self.enable_website_check and self.websites:
            checks.append(f"Website (URLs: {', '.join(self.websites)})")
        if self.enable_ssl_check:
            checks.append(f"SSL Certificates (domains: {', '.join(self.ssl_check_domains)})")

        self.logger.info("Active checks: %s", len(checks))
        for check in checks:
            self.logger.info("  - %s", check)

        if self.show_only_success:
            self.logger.info("Filtering: Showing only SUCCESSFUL results")
        elif self.show_only_failure:
            self.logger.info("Filtering: Showing only FAILED results")
        else:
            self.logger.info("Filtering: Showing ALL results")

        channels: List[str] = []
        if self.slack_webhook_url:
            channels.append("Slack")
        if self.teams_webhook_url:
            channels.append("Teams")
        if self.discord_webhook_url:
            channels.append("Discord")

        if channels:
            repeat_info = (
                f", repeat={self.alert_repeat_interval}s"
                if self.alert_repeat_interval > 0
                else ""
            )
            self.logger.info(
                "Notifications: %s (threshold=%s, recovery=%s%s)",
                ", ".join(channels),
                self.alert_threshold,
                "on" if self.notify_recovery else "off",
                repeat_info,
            )
        else:
            self.logger.info("Notifications: none configured")

        if self.enable_prometheus:
            self.logger.info(
                "Prometheus metrics: ENABLED (http://%s:%s/metrics)",
                self.prometheus_bind_address,
                self.prometheus_port,
            )
        else:
            self.logger.info("Prometheus metrics: DISABLED")

        if self.enable_adaptive_backoff:
            self.logger.info(
                "Adaptive backoff: ENABLED (min: %ss, max: %ss)",
                self.backoff_min_seconds,
                self.backoff_max_seconds
            )
            self.logger.info(
                "Circuit breaker: threshold=%s failures, cooldown=%ss",
                self.circuit_breaker_threshold,
                self.circuit_breaker_cooldown
            )
        else:
            self.logger.info("Adaptive backoff: DISABLED")

        self.logger.info("===============================")

    async def run(self, once: bool = False) -> None:
        self.output_status_summary()
        if not once:
            self._start_prometheus_server()

        if self.enable_advanced_stats:
            self.logger.info("Advanced statistics tracking: ENABLED")
            if self.summary_interval > 0:
                self.logger.info("Statistics summary interval: %s seconds", self.summary_interval)
            if self.store_stats_log:
                self.logger.info("Statistics logging: ENABLED -> %s", self.stats_log_file)
            if self.flap_threshold > 0:
                self.logger.info(
                    "Flapping detection threshold: %s status changes in %ss",
                    self.flap_threshold,
                    self.flap_window_seconds,
                )

        # Initialize async resources
        self.http_session = aiohttp.ClientSession()
        self.dns_resolver = aiodns.DNSResolver()
        self._stop_event = asyncio.Event()
        self._last_stats_save = time.monotonic()

        loop = asyncio.get_running_loop()
        registered_signals: List[signal.Signals] = []
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self._stop_event.set)
                registered_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass

        try:
            while not self._stop_event.is_set():
                loop_start = time.monotonic()
                self._filter_log_tracker.clear()

                if self._check_jobs:
                    # Run all check jobs concurrently; return_exceptions=True so
                    # a crash in one check type does not cancel the others.
                    tasks = [job() for job in self._check_jobs]
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    for result in results:
                        if isinstance(result, Exception):
                            self.logger.error("Check job raised an unexpected exception: %r", result)

                self._maybe_output_summary()
                self._maybe_save_stats()

                if once or self._stop_event.is_set():
                    break

                elapsed = time.monotonic() - loop_start
                remaining = max(0.0, self.interval - elapsed)

                # Add symmetric jitter (±jitter_seconds/2) so the effective
                # interval is centred on the configured value, not always longer.
                jitter = random.uniform(-self.jitter_seconds / 2, self.jitter_seconds / 2)
                sleep_time = max(0.0, remaining + jitter)

                if self.verbose:
                    self.logger.debug("Sleeping for %.2fs (interval: %ss, jitter: %.2fs)", sleep_time, self.interval, jitter)

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_time)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            self.logger.info("Main loop cancelled")
            raise
        except KeyboardInterrupt:
            self.logger.info("Shutting down gracefully...")
        finally:
            for sig in registered_signals:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass
            await self._cleanup()

    async def _cleanup(self) -> None:
        self.logger.info("PingPanda shutting down...")
        if self.log_to_terminal and not self.logger.isEnabledFor(logging.INFO):
            print("\nPingPanda shutting down...", flush=True)

        if self.http_session:
            await self.http_session.close()
            self.http_session = None

        if self.dns_resolver:
            self.dns_resolver.cancel()
            self.dns_resolver = None

        # Give each check type a chance to release its own resources
        # (e.g. SSLCheck shuts down its ThreadPoolExecutor here).
        if hasattr(self, "_check_instances"):
            await asyncio.gather(
                *[c.close() for c in self._check_instances.values()],
                return_exceptions=True,
            )

        if self.stats_manager:
            self.stats_manager.save()
            self.logger.info("Final statistics:")
            self._output_stats_summary()


__all__ = ["PingPanda", "NormalizedConfig"]
