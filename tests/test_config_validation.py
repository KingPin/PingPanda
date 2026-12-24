"""Tests for configuration validation."""

import logging
import sys
import tempfile

import pytest

from pingpanda_core.app import PingPanda, NormalizedConfig
from pingpanda_core.checks import SSLCheck
from pingpanda_core.registry import CheckDependencies


def test_mutually_exclusive_filters_are_disabled():
    """Both show filters enabled should disable both."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config = {
            "SHOW_ONLY_SUCCESS": "true",
            "SHOW_ONLY_FAILURE": "true",
            "LOG_TO_FILE": "false",
            "LOG_DIR": tmpdir,
        }
        app = PingPanda(config)
        assert app.show_only_success is False
        assert app.show_only_failure is False


def test_ssl_check_disabled_without_domains():
    """SSL check should be disabled if no domains specified."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config = {
            "ENABLE_SSL_CHECK": "true",
            "SSL_CHECK_DOMAINS": "",
            "LOG_TO_FILE": "false",
            "LOG_DIR": tmpdir,
        }
        app = PingPanda(config)
        assert app.enable_ssl_check is False


def test_website_check_disabled_without_urls():
    """Website check should be disabled if no URLs specified."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config = {
            "ENABLE_WEBSITE_CHECK": "true",
            "CHECK_WEBSITE": "",
            "LOG_TO_FILE": "false",
            "LOG_DIR": tmpdir,
        }
        app = PingPanda(config)
        assert app.enable_website_check is False


def test_invalid_stats_log_format_defaults_to_csv():
    """Invalid stats log format should default to csv."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config = {
            "STATS_LOG_FORMAT": "xml",
            "LOG_TO_FILE": "false",
            "LOG_DIR": tmpdir,
        }
        app = PingPanda(config)
        assert app.stats_log_format == "csv"


def test_backoff_max_corrected_if_less_than_min(caplog):
    """Backoff max should warn and be set equal to min if it's less."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config = {
            "BACKOFF_MIN_SECONDS": "100",
            "BACKOFF_MAX_SECONDS": "50",
            "LOG_TO_FILE": "false",
            "LOG_DIR": tmpdir,
        }
        with caplog.at_level(logging.WARNING, logger="pingpanda"):
            app = PingPanda(config)
        assert app.backoff_max_seconds == app.backoff_min_seconds == 100.0
        assert "BACKOFF_MAX_SECONDS" in caplog.text


def test_invalid_success_http_codes_skipped():
    with tempfile.TemporaryDirectory() as tmpdir:
        app = PingPanda(
            {
                "SUCCESS_HTTP_CODES": "200,bad,204",
                "LOG_TO_FILE": "false",
                "LOG_DIR": tmpdir,
            }
        )
        assert app.success_http_codes == [200, 204]

        fallback_app = PingPanda(
            {
                "SUCCESS_HTTP_CODES": "nope",
                "LOG_TO_FILE": "false",
                "LOG_DIR": tmpdir,
            }
        )
        assert fallback_app.success_http_codes == [200]


def test_numeric_bounds_and_ssl_thresholds_clamped():
    with tempfile.TemporaryDirectory() as tmpdir:
        app = PingPanda(
            {
                "INTERVAL": "0",
                "RETRY_COUNT": "0",
                "JITTER_SECONDS": "-5",
                "ALERT_THRESHOLD": "0",
                "SSL_WARN_DAYS": "10",
                "SSL_CRITICAL_DAYS": "30",
                "LOG_TO_FILE": "false",
                "LOG_DIR": tmpdir,
            }
        )
        assert app.interval == 1
        assert app.retry_count == 1
        assert app.jitter_seconds == 0.0
        assert app.alert_threshold == 1
        assert app.ssl_critical_days == 10


def test_unsafe_status_dir_rejected():
    with tempfile.TemporaryDirectory() as tmpdir, tempfile.TemporaryDirectory() as outside:
        app = PingPanda(
            {
                "STATUS_DIR": outside,
                "LOG_TO_FILE": "false",
                "LOG_DIR": tmpdir,
            }
        )
        assert app.persistence.status_dir.startswith(tmpdir)


def test_repeated_instantiation_does_not_duplicate_handlers():
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = {"LOG_TO_FILE": "false", "LOG_DIR": tmpdir}
        app1 = PingPanda(cfg)
        count_after_first = len(app1.logger.handlers)
        app2 = PingPanda(cfg)
        assert len(app2.logger.handlers) == count_after_first


def test_valid_configuration_passes():
    """Valid configuration should not trigger warnings."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config = {
            "SHOW_ONLY_SUCCESS": "false",
            "SHOW_ONLY_FAILURE": "false",
            "ENABLE_SSL_CHECK": "true",
            "SSL_CHECK_DOMAINS": "example.com",
            "STATS_LOG_FORMAT": "json",
            "BACKOFF_MIN_SECONDS": "10",
            "BACKOFF_MAX_SECONDS": "300",
            "LOG_TO_FILE": "false",
            "LOG_DIR": tmpdir,
        }
        app = PingPanda(config)
        assert app.show_only_success is False
        assert app.show_only_failure is False
        assert app.enable_ssl_check is True
        assert app.stats_log_format == "json"
        assert app.backoff_min_seconds == 10.0
        assert app.backoff_max_seconds == 300.0


def test_normalized_config_aliases():
    """NormalizedConfig should resolve known aliases to canonical keys."""
    cfg = NormalizedConfig({
        "SUMMARY_INTERVAL": "60",          # alias → summary_interval_seconds
        "FLAPPING_THRESHOLD": "3",          # alias → flap_threshold
        "ENABLE_STATS_LOGGING": "true",     # alias → store_stats_log
        "LOG_ROTATION_SIZE": "2097152",     # alias → stats_log_max_size
    })
    # Keys are stored under canonical names
    assert cfg["summary_interval_seconds"] == "60"
    assert cfg["flap_threshold"] == "3"
    assert cfg["store_stats_log"] == "true"
    assert cfg["stats_log_max_size"] == "2097152"
    # get() also resolves via alias
    assert cfg.get("summary_interval") == "60"
    assert cfg.get("flapping_window") is None


@pytest.mark.parametrize("domain,expected_host,expected_port", [
    # Plain hostname
    ("example.com", "example.com", 443),
    # hostname:port
    ("example.com:8443", "example.com", 8443),
    # Bracketed IPv6, default port
    ("[2001:db8::1]", "2001:db8::1", 443),
    # Bracketed IPv6 with port
    ("[2001:db8::1]:8443", "2001:db8::1", 8443),
    # Bare IPv6 (no port)
    ("2001:db8::1", "2001:db8::1", 443),
    # Loopback IPv6
    ("::1", "::1", 443),
])
def test_ssl_parse_domain(domain, expected_host, expected_port):
    """_parse_domain handles plain hosts, host:port, and IPv6 variants."""
    # Build a minimal stub — _parse_domain is a pure method with no deps.
    deps = CheckDependencies(app=None, stats=None)  # type: ignore[arg-type]
    check = object.__new__(SSLCheck)
    check.deps = deps
    host, port = check._parse_domain(domain)
    assert host == expected_host
    assert port == expected_port


def test_verbose_sets_logger_level_to_debug():
    with tempfile.TemporaryDirectory() as tmpdir:
        app = PingPanda(
            {
                "VERBOSE": "true",
                "LOG_LEVEL": "INFO",
                "LOG_TO_FILE": "false",
                "LOG_DIR": tmpdir,
            }
        )
        assert app.logger.level == logging.DEBUG


def test_console_handler_uses_stdout():
    with tempfile.TemporaryDirectory() as tmpdir:
        app = PingPanda(
            {
                "LOG_TO_TERMINAL": "true",
                "LOG_TO_FILE": "false",
                "LOG_DIR": tmpdir,
            }
        )
        stream_handlers = [
            h for h in app.logger.handlers if isinstance(h, logging.StreamHandler)
        ]
        assert stream_handlers
        assert stream_handlers[0].stream is sys.stdout


def test_status_summary_not_duplicated_and_includes_notifications_and_prometheus(capsys):
    with tempfile.TemporaryDirectory() as tmpdir:
        app = PingPanda(
            {
                "LOG_LEVEL": "INFO",
                "LOG_TO_TERMINAL": "true",
                "LOG_TO_FILE": "false",
                "LOG_DIR": tmpdir,
                "SLACK_WEBHOOK_URL": "https://hooks.slack.test/abc",
                "ALERT_THRESHOLD": "2",
                "ALERT_REPEAT_INTERVAL_SECONDS": "600",
                "ENABLE_PROMETHEUS": "false",
            }
        )
        capsys.readouterr()
        app.output_status_summary()
        out = capsys.readouterr().out
        assert out.count("=== PingPanda Status Summary ===") == 1
        assert "Notifications: Slack (threshold=2, recovery=on, repeat=600.0s)" in out
        assert "Prometheus metrics: DISABLED" in out


@pytest.mark.asyncio
async def test_prometheus_server_deferred_until_run_without_once(monkeypatch):
    from unittest.mock import MagicMock

    start_server = MagicMock()
    fake_exports = {
        "CollectorRegistry": MagicMock(),
        "Counter": MagicMock(),
        "Gauge": MagicMock(),
        "Summary": MagicMock(),
        "start_http_server": start_server,
    }
    monkeypatch.setattr(PingPanda, "_ensure_prometheus", classmethod(lambda cls: fake_exports))

    with tempfile.TemporaryDirectory() as tmpdir:
        app = PingPanda(
            {
                "LOG_TO_FILE": "false",
                "LOG_DIR": tmpdir,
                "ENABLE_DNS": "false",
                "ENABLE_PING": "false",
                "ENABLE_WEBSITE_CHECK": "false",
                "ENABLE_SSL_CHECK": "false",
                "ENABLE_PROMETHEUS": "true",
                "PROMETHEUS_PORT": "19090",
                "INTERVAL": "60",
                "JITTER_SECONDS": "0",
            }
        )
        # __init__ and output_status_summary must not bind the HTTP port.
        start_server.assert_not_called()
        app.output_status_summary()
        start_server.assert_not_called()

        # --once must not bind the HTTP port either.
        await app.run(once=True)
        start_server.assert_not_called()

        # Normal run() starts the HTTP server once.
        class StopCheck:
            async def run(self):
                app._stop_event.set()

            async def close(self):
                pass

        stop_check = StopCheck()
        app._check_instances = {"stop": stop_check}
        app._check_jobs = [stop_check.run]

        await app.run(once=False)
        start_server.assert_called_once_with(
            19090,
            addr="127.0.0.1",
            registry=app.prometheus_registry,
        )

