import sys
import asyncio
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
