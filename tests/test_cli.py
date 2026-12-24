import sys
import asyncio
import pytest
import pingpanda


def test_main_invokes_monitor_with_config(monkeypatch, tmp_path):
    config_file = tmp_path / "config.conf"
    # Use keys that are in _KNOWN_ENV_KEYS; unknown keys are filtered for security.
    config_file.write_text(
        "PING_IPS=8.8.8.8  # inline comment should be stripped\n"
        "# Comment-only line\n"
        "INTERVAL=30\n",
        encoding="utf-8",
    )

    captured = {}

    class DummyMonitor:
        def __init__(self, config):
            captured["config"] = config

        async def run(self):
            captured["ran"] = True

    monkeypatch.setenv("DOMAINS", "example.com")
    monkeypatch.setattr(pingpanda, "PingPandaApp", DummyMonitor)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pingpanda",
            "-c",
            str(config_file),
            "--show-only-success",
        ],
    )

    pingpanda.main()

    config = captured["config"]
    assert config["PING_IPS"] == "8.8.8.8"     # inline comment stripped
    assert config["INTERVAL"] == "30"
    assert config["SHOW_ONLY_SUCCESS"] == "true"
    assert captured.get("ran") is True
    assert config["DOMAINS"] == "example.com"


def test_load_config_preserves_aliases_and_repeat_interval(monkeypatch):
    monkeypatch.setenv("SUMMARY_INTERVAL", "120")
    monkeypatch.setenv("FLAPPING_THRESHOLD", "4")
    monkeypatch.setenv("ALERT_REPEAT_INTERVAL_SECONDS", "600")
    monkeypatch.setattr(sys, "argv", ["pingpanda"])

    args = pingpanda.parse_args()
    config = pingpanda.load_config(args)

    assert config["SUMMARY_INTERVAL"] == "120"
    assert config["FLAPPING_THRESHOLD"] == "4"
    assert config["ALERT_REPEAT_INTERVAL_SECONDS"] == "600"


def test_parse_config_file_fallback_preserves_hash_without_leading_space(tmp_path):
    cfg_file = tmp_path / "fallback.conf"
    cfg_file.write_text(
        "SLACK_CHANNEL=#alerts\n"
        "DOMAINS=example.com  # trailing comment\n"
        'DISCORD_USERNAME="Ping Panda #1"\n',
        encoding="utf-8",
    )

    config = {}
    pingpanda._parse_config_file_fallback(str(cfg_file), config)

    assert config["SLACK_CHANNEL"] == "#alerts"
    assert config["DOMAINS"] == "example.com"
    assert config["DISCORD_USERNAME"] == "Ping Panda #1"


def test_load_config_loads_dotenv_and_env_overrides(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "INTERVAL=45\n"
        "DOMAINS=from-dotenv.example\n"
        "UNKNOWN_DOTENV_KEY=ignored\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DOMAINS", "from-env.example")
    monkeypatch.delenv("INTERVAL", raising=False)
    monkeypatch.setattr(sys, "argv", ["pingpanda"])

    config = pingpanda.load_config(pingpanda.parse_args())

    assert config["INTERVAL"] == "45"
    assert config["DOMAINS"] == "from-env.example"
    assert "UNKNOWN_DOTENV_KEY" not in config


def test_load_config_warns_on_unknown_keys_in_explicit_config(monkeypatch, tmp_path, capsys):
    cfg_file = tmp_path / "typo.conf"
    cfg_file.write_text("INTERVAL=20\nINTERVALL=99\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["pingpanda", "-c", str(cfg_file)])

    config = pingpanda.load_config(pingpanda.parse_args())

    captured = capsys.readouterr()
    assert config["INTERVAL"] == "20"
    assert "INTERVALL" not in config
    assert "ignoring unknown config key 'INTERVALL'" in captured.err


def test_load_config_does_not_warn_on_bare_known_key(monkeypatch, tmp_path, capsys):
    cfg_file = tmp_path / "bare.conf"
    cfg_file.write_text("INTERVAL\nUNKNOWN_TYPO\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["pingpanda", "-c", str(cfg_file)])

    config = pingpanda.load_config(pingpanda.parse_args())

    err = capsys.readouterr().err
    assert "INTERVAL" not in config
    assert "ignoring unknown config key 'INTERVAL'" not in err
    assert "ignoring unknown config key 'UNKNOWN_TYPO'" in err


def test_load_config_exits_nonzero_when_config_file_missing(monkeypatch, tmp_path, capsys):
    missing = tmp_path / "does-not-exist.conf"
    monkeypatch.setattr(sys, "argv", ["pingpanda", "-c", str(missing)])

    with pytest.raises(SystemExit) as exc_info:
        pingpanda.load_config(pingpanda.parse_args())

    assert exc_info.value.code == 2
    assert "config file not found" in capsys.readouterr().err


def test_main_check_config_prints_summary_without_running(monkeypatch):
    events = []

    class DummyMonitor:
        def __init__(self, config):
            events.append("init")

        def output_status_summary(self):
            events.append("summary")

        async def run(self, once=False):
            events.append("run")

    monkeypatch.setattr(pingpanda, "PingPandaApp", DummyMonitor)
    monkeypatch.setattr(sys, "argv", ["pingpanda", "--check-config"])

    pingpanda.main()

    assert events == ["init", "summary"]


@pytest.mark.parametrize("result,expected_code", [(True, 0), (False, 1)])
def test_main_test_notify_exit_code(monkeypatch, result, expected_code):
    class DummyMonitor:
        def __init__(self, config):
            pass

        async def test_notifications(self):
            return result

    monkeypatch.setattr(pingpanda, "PingPandaApp", DummyMonitor)
    monkeypatch.setattr(sys, "argv", ["pingpanda", "--test-notify"])

    with pytest.raises(SystemExit) as exc_info:
        pingpanda.main()

    assert exc_info.value.code == expected_code


def test_main_once_passes_once_true(monkeypatch):
    captured = {}

    class DummyMonitor:
        def __init__(self, config):
            pass

        async def run(self, once=False):
            captured["once"] = once

    monkeypatch.setattr(pingpanda, "PingPandaApp", DummyMonitor)
    monkeypatch.setattr(sys, "argv", ["pingpanda", "--once"])

    pingpanda.main()

    assert captured["once"] is True
