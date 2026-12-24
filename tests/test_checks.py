import logging
import pytest
import asyncio
import aiohttp
from unittest.mock import MagicMock, AsyncMock, patch

import pingpanda_core.checks as checks_module
from pingpanda_core.backoff import FailureTracker
from pingpanda_core.checks import CheckDependencies, DNSCheck, PingCheck, SSLCheck, WebsiteCheck


class DummyApp:
    def __init__(self):
        self.logger = logging.getLogger(f"pingpanda.tests.checks.{id(self)}")
        self.logger.propagate = False
        self.logger.addHandler(logging.NullHandler())
        self.show_only_success = False
        self.show_only_failure = False
        self.enable_prometheus = False
        self.verbose = False
        self.retry_count = 2
        self.notifications = []
        self.enable_dns = False
        self.domains = []
        self.enable_ping = False
        self.ping_ips = []
        self.enable_website_check = False
        self.websites = []
        self.success_http_codes = [200]
        self.enable_ssl_check = False
        self.ssl_check_domains = []
        self.ssl_warn_days = 30
        self.ssl_critical_days = 7
        self.flap_threshold = 3
        self.flap_window_seconds = 300
        self.failure_tracker = FailureTracker(enable_backoff=False)
        self.http_session = None
        self.dns_resolver = None
        # Prometheus metrics
        self.dns_status = None
        self.dns_response_time = None
        self.ping_status = None
        self.ping_response_time = None
        self.website_status = None
        self.website_response_time = None
        self.ssl_status = None
        self.ssl_days_remaining = None
        self.ssl_errors = None

    def _should_log_result(self, is_success):
        return True

    async def send_notification(
        self, message, status, check_type, target, bypass_threshold=False
    ):
        self.notifications.append(
            {
                "message": message,
                "status": status,
                "type": check_type,
                "target": target,
                "bypass_threshold": bypass_threshold,
            }
        )


@pytest.mark.asyncio
async def test_dns_check_success(monkeypatch):
    app = DummyApp()
    app.enable_dns = True
    app.domains = ["example.com"]

    # Mock aiodns resolver
    mock_resolver = MagicMock()
    # query is async
    mock_resolver.query = AsyncMock(return_value="93.184.216.34")
    app.dns_resolver = mock_resolver

    await DNSCheck(CheckDependencies(app=app, stats=None)).run()

    assert len(app.notifications) == 1
    assert app.notifications[0]["status"] == "ok"
    assert app.notifications[0]["type"] == "DNS"


@pytest.mark.asyncio
async def test_ping_check_failure(monkeypatch):
    app = DummyApp()
    app.enable_ping = True
    app.ping_ips = ["1.1.1.1"]

    # Mock aioping.ping to raise exception
    monkeypatch.setattr(checks_module.aioping, "ping", AsyncMock(side_effect=Exception("Ping failed")))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    await PingCheck(CheckDependencies(app=app, stats=None)).run()

    assert len(app.notifications) == 1
    assert app.notifications[0]["status"] == "error"
    assert app.notifications[0]["type"] == "Ping"


@pytest.mark.asyncio
async def test_website_check_non_success(monkeypatch):
    app = DummyApp()
    app.enable_website_check = True
    app.websites = ["https://service"]
    app.success_http_codes = [200]

    # Mock aiohttp session
    mock_session = MagicMock()
    mock_response = AsyncMock()
    mock_response.status = 500
    # __aenter__ returns the response
    mock_response.__aenter__.return_value = mock_response
    mock_response.__aexit__.return_value = None
    # raise_for_status is synchronous in aiohttp 3.x and raises ClientResponseError
    mock_response.raise_for_status = MagicMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=MagicMock(), history=(), status=500
        )
    )

    mock_session.get.return_value = mock_response
    app.http_session = mock_session

    await WebsiteCheck(CheckDependencies(app=app, stats=None)).run()

    assert len(app.notifications) == 1
    assert app.notifications[0]["status"] == "error"
    assert app.notifications[0]["type"] == "Website"


@pytest.mark.asyncio
async def test_ssl_check_warning(monkeypatch):
    app = DummyApp()
    app.enable_prometheus = True
    app.enable_ssl_check = True
    app.ssl_check_domains = ["example.com"]
    app.ssl_warn_days = 30
    app.ssl_critical_days = 7
    app.failure_tracker = FailureTracker(enable_backoff=True)

    mock_status = MagicMock()
    mock_days = MagicMock()
    mock_errors = MagicMock()
    app.ssl_status = mock_status
    app.ssl_days_remaining = mock_days
    app.ssl_errors = mock_errors

    monkeypatch.setattr(SSLCheck, "_get_ssl_days_remaining", lambda self, host, port: 10)

    check = SSLCheck(CheckDependencies(app=app, stats=None))
    await check.run()
    await check.close()

    assert len(app.notifications) == 1
    assert app.notifications[0]["status"] == "warning"
    assert app.notifications[0]["type"] == "SSL"
    mock_status.labels.assert_called_once_with(domain="example.com")
    mock_status.labels.return_value.set.assert_called_once_with(1)
    mock_days.labels.assert_called_once_with(domain="example.com")
    mock_days.labels.return_value.set.assert_called_once_with(10)
    mock_errors.labels.assert_not_called()
    state = app.failure_tracker.get_state("ssl:example.com")
    assert state["consecutive_failures"] == 0


@pytest.mark.asyncio
async def test_ssl_check_critical_reports_error(monkeypatch):
    app = DummyApp()
    app.enable_prometheus = True
    app.enable_ssl_check = True
    app.ssl_check_domains = ["example.com"]
    app.ssl_warn_days = 30
    app.ssl_critical_days = 7
    app.failure_tracker = FailureTracker(enable_backoff=True)

    mock_status = MagicMock()
    mock_days = MagicMock()
    mock_errors = MagicMock()
    app.ssl_status = mock_status
    app.ssl_days_remaining = mock_days
    app.ssl_errors = mock_errors

    monkeypatch.setattr(SSLCheck, "_get_ssl_days_remaining", lambda self, host, port: 3)

    check = SSLCheck(CheckDependencies(app=app, stats=None))
    await check.run()
    await check.close()

    assert len(app.notifications) == 1
    assert app.notifications[0]["status"] == "error"
    mock_status.labels.return_value.set.assert_called_once_with(0)
    mock_errors.labels.return_value.inc.assert_called_once()
    state = app.failure_tracker.get_state("ssl:example.com")
    assert state["consecutive_failures"] == 1


def test_ssl_check_lazy_executor():
    app = DummyApp()
    check = SSLCheck(CheckDependencies(app=app, stats=None))
    assert check._executor is None


@pytest.mark.asyncio
async def test_website_check_non_4xx_unexpected_status(monkeypatch):
    app = DummyApp()
    app.enable_prometheus = True
    app.enable_website_check = True
    app.websites = ["https://service"]
    app.success_http_codes = [200]
    app.retry_count = 1

    mock_status = MagicMock()
    mock_errors = MagicMock()
    app.website_status = mock_status
    app.website_errors = mock_errors

    mock_response = AsyncMock()
    mock_response.status = 204
    mock_response.__aenter__.return_value = mock_response
    mock_response.__aexit__.return_value = None
    # raise_for_status() does NOT raise for 204
    mock_response.raise_for_status = MagicMock(return_value=None)

    mock_session = MagicMock()
    mock_session.get.return_value = mock_response
    app.http_session = mock_session

    await WebsiteCheck(CheckDependencies(app=app, stats=None)).run()

    assert len(app.notifications) == 1
    assert app.notifications[0]["status"] == "error"
    assert "HTTP 204" in app.notifications[0]["message"]
    mock_status.labels.return_value.set.assert_called_once_with(0)
    mock_errors.labels.return_value.inc.assert_called_once()


@pytest.mark.asyncio
async def test_website_check_retries_timeout_and_formats_message(monkeypatch):
    app = DummyApp()
    app.enable_website_check = True
    app.websites = ["https://slow.example"]
    app.retry_count = 2
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    attempts = 0

    class TimeoutCtx:
        async def __aenter__(self):
            nonlocal attempts
            attempts += 1
            raise asyncio.TimeoutError()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    mock_session = MagicMock()
    mock_session.get.side_effect = lambda *a, **kw: TimeoutCtx()
    app.http_session = mock_session

    await WebsiteCheck(CheckDependencies(app=app, stats=None)).run()

    assert attempts == 2
    assert len(app.notifications) == 1
    assert "timed out" in app.notifications[0]["message"].lower()


@pytest.mark.asyncio
async def test_dns_check_catches_unexpected_exception(monkeypatch):
    app = DummyApp()
    app.enable_prometheus = True
    app.enable_dns = True
    app.domains = ["example.com"]
    app.retry_count = 1

    mock_status = MagicMock()
    mock_errors = MagicMock()
    app.dns_status = mock_status
    app.dns_errors = mock_errors

    mock_resolver = MagicMock()
    mock_resolver.query = AsyncMock(side_effect=RuntimeError("resolver boom"))
    app.dns_resolver = mock_resolver

    await DNSCheck(CheckDependencies(app=app, stats=None)).run()

    assert len(app.notifications) == 1
    assert app.notifications[0]["status"] == "error"
    mock_status.labels.return_value.set.assert_called_once_with(0)
    mock_errors.labels.return_value.inc.assert_called_once()


@pytest.mark.asyncio
async def test_dns_latency_excludes_retry_sleep(monkeypatch):
    app = DummyApp()
    app.enable_prometheus = True
    app.enable_dns = True
    app.domains = ["example.com"]
    app.retry_count = 2
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    mock_status = MagicMock()
    mock_rt = MagicMock()
    app.dns_status = mock_status
    app.dns_response_time = mock_rt

    # Fail attempt 1 (takes 1.0s including sleep), succeed attempt 2 (takes 0.02s).
    clock_values = iter([0.0, 1.0, 1.02])
    monkeypatch.setattr(checks_module.time, "perf_counter", lambda: next(clock_values))

    mock_resolver = MagicMock()
    mock_resolver.query = AsyncMock(
        side_effect=[checks_module.aiodns.error.DNSError(1, "temp"), "1.2.3.4"]
    )
    app.dns_resolver = mock_resolver

    await DNSCheck(CheckDependencies(app=app, stats=None)).run()

    observed = mock_rt.labels.return_value.observe.call_args[0][0]
    assert abs(observed - 0.02) < 1e-6


@pytest.mark.asyncio
async def test_website_latency_excludes_retry_sleep(monkeypatch):
    app = DummyApp()
    app.enable_prometheus = True
    app.enable_website_check = True
    app.websites = ["https://service"]
    app.success_http_codes = [200]
    app.retry_count = 2
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    mock_status = MagicMock()
    mock_rt = MagicMock()
    app.website_status = mock_status
    app.website_response_time = mock_rt

    # Init (0.0), attempt 1 start (0.0), attempt 1 elapsed (0.1),
    # attempt 2 start (2.0), attempt 2 elapsed (2.03).
    clock_values = iter([0.0, 0.0, 0.1, 2.0, 2.03])
    monkeypatch.setattr(checks_module.time, "perf_counter", lambda: next(clock_values))

    ok_resp = AsyncMock()
    ok_resp.status = 200
    ok_resp.__aenter__.return_value = ok_resp
    ok_resp.__aexit__.return_value = None

    err_resp = AsyncMock()
    err_resp.status = 503
    err_resp.__aenter__.return_value = err_resp
    err_resp.__aexit__.return_value = None
    err_resp.raise_for_status = MagicMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=MagicMock(), history=(), status=503
        )
    )

    mock_session = MagicMock()
    mock_session.get.side_effect = [err_resp, ok_resp]
    app.http_session = mock_session

    await WebsiteCheck(CheckDependencies(app=app, stats=None)).run()

    observed = mock_rt.labels.return_value.observe.call_args[0][0]
    assert abs(observed - 0.03) < 1e-6


@pytest.mark.asyncio
async def test_prometheus_metrics_updated_on_success(monkeypatch):
    """Test that prometheus metrics are set when checks succeed."""
    app = DummyApp()
    app.enable_prometheus = True
    app.enable_dns = True
    app.domains = ["example.com"]
    
    # Mock prometheus gauges and summaries
    mock_status = MagicMock()
    mock_response_time = MagicMock()
    app.dns_status = mock_status
    app.dns_response_time = mock_response_time
    
    # Mock aiodns resolver
    mock_resolver = MagicMock()
    mock_resolver.query = AsyncMock(return_value="93.184.216.34")
    app.dns_resolver = mock_resolver
    
    await DNSCheck(CheckDependencies(app=app, stats=None)).run()
    
    # Verify metrics were updated (using keyword args)
    mock_status.labels.assert_called_once_with(domain="example.com")
    mock_status.labels.return_value.set.assert_called_once_with(1)  # 1 = OK
    mock_response_time.labels.assert_called_once_with(domain="example.com")
    mock_response_time.labels.return_value.observe.assert_called_once()


@pytest.mark.asyncio
async def test_prometheus_metrics_updated_on_failure(monkeypatch):
    """Test that prometheus metrics are set when checks fail."""
    app = DummyApp()
    app.enable_prometheus = True
    app.enable_ping = True
    app.ping_ips = ["1.1.1.1"]
    
    # Mock prometheus metrics
    mock_status = MagicMock()
    mock_errors = MagicMock()
    app.ping_status = mock_status
    app.ping_errors = mock_errors
    
    # Mock aioping.ping to raise exception
    monkeypatch.setattr(checks_module.aioping, "ping", AsyncMock(side_effect=Exception("Ping failed")))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    
    await PingCheck(CheckDependencies(app=app, stats=None)).run()
    
    # Verify error metrics were updated (using keyword args)
    mock_status.labels.assert_called_with(target="1.1.1.1")
    mock_status.labels.return_value.set.assert_called_with(0)  # 0 = ERROR
    mock_errors.labels.assert_called_with(target="1.1.1.1")
    mock_errors.labels.return_value.inc.assert_called_once()


@pytest.mark.asyncio
async def test_check_failures_log_error_with_reason(monkeypatch, caplog):
    app = DummyApp()
    app.logger.propagate = True
    app.retry_count = 1
    app.enable_dns = True
    app.domains = ["bad.example"]
    app.enable_ping = True
    app.ping_ips = ["192.0.2.1"]
    app.enable_website_check = True
    app.websites = ["https://bad.example"]
    app.enable_ssl_check = True
    app.ssl_check_domains = ["bad.example"]

    mock_resolver = MagicMock()
    mock_resolver.query = AsyncMock(side_effect=RuntimeError("dns boom"))
    app.dns_resolver = mock_resolver

    monkeypatch.setattr(
        checks_module.aioping, "ping", AsyncMock(side_effect=OSError("network unreachable"))
    )

    mock_response = AsyncMock()
    mock_response.status = 502
    mock_response.__aenter__.return_value = mock_response
    mock_response.__aexit__.return_value = None
    mock_response.raise_for_status = MagicMock(
        side_effect=aiohttp.ClientResponseError(
            request_info=MagicMock(), history=(), status=502
        )
    )
    mock_session = MagicMock()
    mock_session.get.return_value = mock_response
    app.http_session = mock_session

    monkeypatch.setattr(
        SSLCheck,
        "_get_ssl_days_remaining",
        MagicMock(side_effect=OSError("ssl handshake failed")),
    )

    with caplog.at_level(logging.ERROR, logger=app.logger.name):
        await DNSCheck(CheckDependencies(app=app, stats=None)).run()
        await PingCheck(CheckDependencies(app=app, stats=None)).run()
        await WebsiteCheck(CheckDependencies(app=app, stats=None)).run()
        ssl_check = SSLCheck(CheckDependencies(app=app, stats=None))
        await ssl_check.run()
        await ssl_check.close()

    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    combined = "\n".join(r.getMessage() for r in error_records)
    assert "dns boom" in combined
    assert "network unreachable" in combined
    assert "HTTP Status: 502" in combined
    assert "ssl handshake failed" in combined


@pytest.mark.asyncio
async def test_ssl_warning_respects_failure_and_success_filters(monkeypatch, caplog):
    monkeypatch.setattr(SSLCheck, "_get_ssl_days_remaining", lambda self, host, port: 15)

    # show_only_failure=True MUST show SSL expiry warnings.
    app_fail = DummyApp()
    app_fail.logger.propagate = True
    app_fail.enable_ssl_check = True
    app_fail.ssl_check_domains = ["warn.example"]
    app_fail.ssl_warn_days = 30
    app_fail.ssl_critical_days = 7
    app_fail._should_log_result = lambda is_success: not is_success

    with caplog.at_level(logging.WARNING, logger=app_fail.logger.name):
        check = SSLCheck(CheckDependencies(app=app_fail, stats=None))
        await check.run()
        await check.close()
    assert any("expires in 15 days (WARNING)" in r.getMessage() for r in caplog.records)

    # show_only_success=True MUST suppress SSL expiry warnings.
    caplog.clear()
    app_ok = DummyApp()
    app_ok.logger.propagate = True
    app_ok.enable_ssl_check = True
    app_ok.ssl_check_domains = ["warn.example"]
    app_ok.ssl_warn_days = 30
    app_ok.ssl_critical_days = 7
    app_ok._should_log_result = lambda is_success: is_success

    with caplog.at_level(logging.WARNING, logger=app_ok.logger.name):
        check = SSLCheck(CheckDependencies(app=app_ok, stats=None))
        await check.run()
        await check.close()
    assert not any("expires in 15 days (WARNING)" in r.getMessage() for r in caplog.records)
