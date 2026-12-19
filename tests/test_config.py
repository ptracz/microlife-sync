"""Config tests: defaults, TOML parsing, validation errors, env overrides."""

from pathlib import Path

import pytest

from microlife_sync.config import (
    AppConfig,
    ConfigError,
    DeviceConfig,
    MqttConfig,
    RecordLayout,
    ScanConfig,
    StorageConfig,
    find_config_file,
    load_config,
)


@pytest.fixture(autouse=True)
def _isolate_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every config test in an empty directory with no inherited env."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MICROLIFE_SYNC_CONFIG", raising=False)


def write_config(tmp_path: Path, text: str, name: str = "config.toml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


FULL_TOML = """
[device]
name_prefix = "BP"
mac = "AA:BB:CC:DD:EE:FF"
layout = "a6"
set_clock = false
read_user_ids = false
pair = true

[scan]
scan_timeout = 5.5
sync_cooldown = 10.0
connect_timeout = 7.0
command_timeout = 3.0
download_timeout = 20.0
download_quiet_timeout = 1.5
retry_attempts = 4
backoff_max = 30.0

[storage]
db_path = "data/m.db"
csv_path = "data/m.csv"
json_path = "data/m.json"

[mqtt]
broker = "broker.example"
port = 1884
topic_prefix = "bp"
username = "u"
password = "p"
qos = 2
retain = true
client_id = "cid"
ha_discovery = true
ha_discovery_prefix = "ha"

[logging]
level = "debug"
"""


def test_defaults_without_file() -> None:
    config = load_config(env={})
    assert config == AppConfig(
        device=DeviceConfig(),
        scan=ScanConfig(),
        storage=StorageConfig(),
        mqtt=None,
        log_level="INFO",
    )


def test_full_toml(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, FULL_TOML), env={})
    assert config.device == DeviceConfig(
        name_prefix="BP",
        mac="AA:BB:CC:DD:EE:FF",
        layout=RecordLayout.A6,
        set_clock=False,
        read_user_ids=False,
        pair=True,
    )
    assert config.scan == ScanConfig(
        scan_timeout=5.5,
        sync_cooldown=10.0,
        connect_timeout=7.0,
        command_timeout=3.0,
        download_timeout=20.0,
        download_quiet_timeout=1.5,
        retry_attempts=4,
        backoff_max=30.0,
    )
    assert config.storage == StorageConfig(
        db_path=Path("data/m.db"), csv_path=Path("data/m.csv"), json_path=Path("data/m.json")
    )
    assert config.mqtt == MqttConfig(
        broker="broker.example",
        port=1884,
        topic_prefix="bp",
        username="u",
        password="p",
        qos=2,
        retain=True,
        client_id="cid",
        ha_discovery=True,
        ha_discovery_prefix="ha",
    )
    assert config.log_level == "DEBUG"


def test_resolved_export_paths_follow_db_path(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, '[storage]\ndb_path = "x/y.db"\n'), env={})
    assert config.storage.resolved_csv() == Path("x/measurements.csv")
    assert config.storage.resolved_json() == Path("x/measurements.json")


def test_layout_auto_and_case(tmp_path: Path) -> None:
    for value, expected in (
        ("auto", None),
        ("", None),
        ("A6", RecordLayout.A6),
        ("bp3gy", "bp3gy"),
    ):
        config = load_config(write_config(tmp_path, f'[device]\nlayout = "{value}"\n'), env={})
        assert config.device.layout == expected


def test_layout_invalid(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="layout"):
        load_config(write_config(tmp_path, '[device]\nlayout = "nope"\n'), env={})


def test_mqtt_requires_broker(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="broker"):
        load_config(write_config(tmp_path, '[mqtt]\nbroker = ""\n'), env={})


def test_mqtt_qos_range(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="qos"):
        load_config(write_config(tmp_path, '[mqtt]\nbroker = "b"\nqos = 3\n'), env={})


def test_mqtt_ha_discovery_defaults(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, '[mqtt]\nbroker = "b"\n'), env={})
    assert config.mqtt == MqttConfig(broker="b")


def test_mqtt_ha_discovery_prefix_must_be_nonempty(tmp_path: Path) -> None:
    text = '[mqtt]\nbroker = "b"\nha_discovery_prefix = ""\n'
    with pytest.raises(ConfigError, match="ha_discovery_prefix"):
        load_config(write_config(tmp_path, text), env={})


def test_retry_attempts_floor(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, "[scan]\nretry_attempts = 0\n"), env={})
    assert config.scan.retry_attempts == 1


def test_invalid_toml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(write_config(tmp_path, "[device\nname = x\n"), env={})


def test_section_must_be_table(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="table"):
        load_config(write_config(tmp_path, "device = 5\n"), env={})


@pytest.mark.parametrize(
    "toml",
    [
        '[device]\nset_clock = "yes"\n',
        "[scan]\nscan_timeout = 'fast'\n",
        "[scan]\nsync_cooldown = true\n",
        '[scan]\nretry_attempts = "3"\n',
        "[device]\nname_prefix = 5\n",
        "[storage]\ndb_path = 7\n",
        '[storage]\ncsv_path = ["a"]\n',
        "[device]\nmac = 12\n",
        "[mqtt]\nbroker = 'b'\nport = 'x'\n",
        '[mqtt]\nbroker = "b"\nha_discovery = "yes"\n',
        "[mqtt]\nbroker = 'b'\nha_discovery_prefix = 5\n",
    ],
)
def test_type_errors_are_config_errors(tmp_path: Path, toml: str) -> None:
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, toml), env={})


def test_missing_explicit_file() -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(Path("nope.toml"), env={})


def test_find_config_file_explicit_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_config(tmp_path, "", name="custom.toml")
    assert find_config_file(path) == path
    monkeypatch.setenv("MICROLIFE_SYNC_CONFIG", str(path))
    assert find_config_file() == path
    config = load_config(env={})  # found via env var
    assert config.device.name_prefix == "BP"


def test_env_overrides(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, FULL_TOML)
    config = load_config(
        config_path,
        env={
            "MICROLIFE_SYNC_MAC": "11:22:33:44:55:66",
            "MICROLIFE_SYNC_NAME_PREFIX": "",
            "MICROLIFE_SYNC_LAYOUT": "bp3gy",
            "MICROLIFE_SYNC_DB_PATH": "env/m.db",
            "MICROLIFE_SYNC_CSV_PATH": "env/m.csv",
            "MICROLIFE_SYNC_JSON_PATH": "env/m.json",
            "MICROLIFE_SYNC_LOG_LEVEL": "warning",
            "MICROLIFE_SYNC_MQTT_BROKER": "other.example",
            "MICROLIFE_SYNC_MQTT_PORT": "1885",
            "MICROLIFE_SYNC_MQTT_USERNAME": "envuser",
            "MICROLIFE_SYNC_MQTT_PASSWORD": "envpass",
            "MICROLIFE_SYNC_MQTT_TOPIC_PREFIX": "envbp",
        },
    )
    assert config.device.mac == "11:22:33:44:55:66"
    assert config.device.name_prefix == ""
    assert config.device.layout is RecordLayout.BP3GY
    assert config.storage.db_path == Path("env/m.db")
    assert config.storage.csv_path == Path("env/m.csv")
    assert config.storage.json_path == Path("env/m.json")
    assert config.log_level == "WARNING"
    assert config.mqtt is not None
    assert config.mqtt.broker == "other.example"
    assert config.mqtt.port == 1885
    assert config.mqtt.username == "envuser"
    assert config.mqtt.password == "envpass"
    assert config.mqtt.topic_prefix == "envbp"
    # untouched values survive the override
    assert config.mqtt.qos == 2
    assert config.mqtt.ha_discovery is True  # file-only key, not env-overridable
    assert config.scan.scan_timeout == 5.5


def test_env_layout_invalid() -> None:
    with pytest.raises(ConfigError, match="LAYOUT"):
        load_config(env={"MICROLIFE_SYNC_LAYOUT": "bogus"})


def test_mqtt_env_ignored_without_section() -> None:
    config = load_config(env={"MICROLIFE_SYNC_MQTT_BROKER": "x"})
    assert config.mqtt is None
