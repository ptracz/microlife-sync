"""Configuration: TOML file with environment-variable overrides (stdlib only).

Search order for the config file: ``--config`` argument, ``MICROLIFE_SYNC_CONFIG``
environment variable, ``./config.toml``, ``/etc/microlife-sync/config.toml``.
When no file is found, built-in defaults are used (MQTT stays disabled).

Example ``config.toml``::

    [device]
    name_prefix = "BP"        # advertised-name filter ("" disables name matching)
    # mac = "AA:BB:CC:DD:EE:FF"  # pin one monitor by MAC (overrides name matching)
    # layout = "auto"            # "auto" | "bp3gy" | "a6"
    set_clock = true
    read_user_ids = true

    [scan]
    scan_timeout = 30.0       # seconds per discovery attempt
    sync_cooldown = 90.0      # min seconds between syncs of the same monitor

    [storage]
    db_path = "/var/lib/microlife-sync/measurements.db"
    # csv_path = ".../measurements.csv"
    # json_path = ".../measurements.json"

    [mqtt]                    # presence of this section enables publishing
    broker = "localhost"
    port = 1883
    topic_prefix = "microlife"
    # username = "..."
    # password = "..."
    qos = 1
    retain = false
    # ha_discovery = false      # publish Home Assistant MQTT discovery configs
    # ha_discovery_prefix = "homeassistant"

Environment overrides (prefix ``MICROLIFE_SYNC_``): ``CONFIG``, ``DB_PATH``,
``CSV_PATH``, ``JSON_PATH``, ``MAC``, ``NAME_PREFIX``, ``LAYOUT``, ``LOG_LEVEL``,
``MQTT_BROKER``, ``MQTT_PORT``, ``MQTT_USERNAME``, ``MQTT_PASSWORD``,
``MQTT_TOPIC_PREFIX``.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .protocol import SERVICE_UUID, RecordLayout

ENV_PREFIX = "MICROLIFE_SYNC_"

DEFAULT_CONFIG_PATHS: tuple[Path, ...] = (
    Path("config.toml"),
    Path("/etc/microlife-sync/config.toml"),
)


class ConfigError(Exception):
    """The configuration file or environment contains an invalid value."""


@dataclass(frozen=True, slots=True)
class DeviceConfig:
    name_prefix: str = "BP"
    mac: str | None = None
    service_uuid: str = SERVICE_UUID
    layout: RecordLayout | None = None  # None = auto-detect per response
    set_clock: bool = True
    read_user_ids: bool = True
    pair: bool = False  # request BLE bonding during connect (verify in Phase 0)


@dataclass(frozen=True, slots=True)
class ScanConfig:
    scan_timeout: float = 30.0
    sync_cooldown: float = 90.0
    connect_timeout: float = 30.0
    command_timeout: float = 10.0
    download_timeout: float = 60.0
    download_quiet_timeout: float = 3.0
    retry_attempts: int = 2
    backoff_max: float = 120.0


@dataclass(frozen=True, slots=True)
class StorageConfig:
    db_path: Path = Path("/var/lib/microlife-sync/measurements.db")
    csv_path: Path | None = None
    json_path: Path | None = None

    def resolved_csv(self) -> Path:
        return self.csv_path or self.db_path.with_name("measurements.csv")

    def resolved_json(self) -> Path:
        return self.json_path or self.db_path.with_name("measurements.json")


@dataclass(frozen=True, slots=True)
class MqttConfig:
    broker: str = "localhost"
    port: int = 1883
    topic_prefix: str = "microlife"
    username: str | None = None
    password: str | None = None
    qos: int = 1
    retain: bool = False
    client_id: str | None = None
    ha_discovery: bool = False
    ha_discovery_prefix: str = "homeassistant"


@dataclass(frozen=True, slots=True)
class AppConfig:
    device: DeviceConfig = field(default_factory=DeviceConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    mqtt: MqttConfig | None = None
    log_level: str = "INFO"


# --- typed TOML accessors -------------------------------------------------------


def _section(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, Mapping):
        raise ConfigError(f"section [{name}] must be a table")
    return value


def _as_bool(mapping: Mapping[str, Any], key: str, default: bool) -> bool:
    if key not in mapping:
        return default
    value = mapping[key]
    if not isinstance(value, bool):
        raise ConfigError(f"'{key}' must be a boolean, got {value!r}")
    return value


def _as_float(mapping: Mapping[str, Any], key: str, default: float) -> float:
    if key not in mapping:
        return default
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"'{key}' must be a number, got {value!r}")
    return float(value)


def _as_int(mapping: Mapping[str, Any], key: str, default: int) -> int:
    if key not in mapping:
        return default
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"'{key}' must be an integer, got {value!r}")
    return value


def _as_str(mapping: Mapping[str, Any], key: str, default: str) -> str:
    if key not in mapping:
        return default
    value = mapping[key]
    if not isinstance(value, str):
        raise ConfigError(f"'{key}' must be a string, got {value!r}")
    return value


def _as_str_opt(mapping: Mapping[str, Any], key: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"'{key}' must be a string, got {value!r}")
    return value


def _as_path(mapping: Mapping[str, Any], key: str, default: Path) -> Path:
    if key not in mapping:
        return default
    value = mapping[key]
    if not isinstance(value, str):
        raise ConfigError(f"'{key}' must be a path string, got {value!r}")
    return Path(value)


def _as_path_opt(mapping: Mapping[str, Any], key: str) -> Path | None:
    """Optional path: None when the key is absent (unlike a fixed default)."""
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"'{key}' must be a path string, got {value!r}")
    return Path(value)


def _as_layout(
    mapping: Mapping[str, Any], key: str, default: RecordLayout | None
) -> RecordLayout | None:
    if key not in mapping:
        return default
    value = mapping[key]
    if not isinstance(value, str):
        raise ConfigError(f"'{key}' must be a string, got {value!r}")
    if value.lower() in ("", "auto"):
        return None
    try:
        return RecordLayout(value.lower())
    except ValueError as error:
        raise ConfigError(f"'{key}' must be one of auto/bp3gy/a6, got {value!r}") from error


# --- section builders -----------------------------------------------------------


def _device_config(raw: Mapping[str, Any]) -> DeviceConfig:
    return DeviceConfig(
        name_prefix=_as_str(raw, "name_prefix", "BP"),
        mac=_as_str_opt(raw, "mac"),
        service_uuid=_as_str(raw, "service_uuid", SERVICE_UUID),
        layout=_as_layout(raw, "layout", None),
        set_clock=_as_bool(raw, "set_clock", True),
        read_user_ids=_as_bool(raw, "read_user_ids", True),
        pair=_as_bool(raw, "pair", False),
    )


def _scan_config(raw: Mapping[str, Any]) -> ScanConfig:
    return ScanConfig(
        scan_timeout=_as_float(raw, "scan_timeout", 30.0),
        sync_cooldown=_as_float(raw, "sync_cooldown", 90.0),
        connect_timeout=_as_float(raw, "connect_timeout", 30.0),
        command_timeout=_as_float(raw, "command_timeout", 10.0),
        download_timeout=_as_float(raw, "download_timeout", 60.0),
        download_quiet_timeout=_as_float(raw, "download_quiet_timeout", 3.0),
        retry_attempts=max(1, _as_int(raw, "retry_attempts", 2)),
        backoff_max=_as_float(raw, "backoff_max", 120.0),
    )


def _storage_config(raw: Mapping[str, Any]) -> StorageConfig:
    return StorageConfig(
        db_path=_as_path(raw, "db_path", Path("/var/lib/microlife-sync/measurements.db")),
        csv_path=_as_path_opt(raw, "csv_path"),
        json_path=_as_path_opt(raw, "json_path"),
    )


def _mqtt_config(raw: Mapping[str, Any] | None) -> MqttConfig | None:
    if raw is None:
        return None
    broker = _as_str(raw, "broker", "localhost")
    if not broker:
        raise ConfigError("[mqtt] requires a non-empty 'broker'")
    qos = _as_int(raw, "qos", 1)
    if qos not in (0, 1, 2):
        raise ConfigError(f"'qos' must be 0, 1 or 2, got {qos}")
    ha_prefix = _as_str(raw, "ha_discovery_prefix", "homeassistant")
    if not ha_prefix:
        raise ConfigError("[mqtt] 'ha_discovery_prefix' must be non-empty")
    return MqttConfig(
        broker=broker,
        port=_as_int(raw, "port", 1883),
        topic_prefix=_as_str(raw, "topic_prefix", "microlife"),
        username=_as_str_opt(raw, "username"),
        password=_as_str_opt(raw, "password"),
        qos=qos,
        retain=_as_bool(raw, "retain", False),
        client_id=_as_str_opt(raw, "client_id"),
        ha_discovery=_as_bool(raw, "ha_discovery", False),
        ha_discovery_prefix=ha_prefix,
    )


# --- loading --------------------------------------------------------------------


def find_config_file(explicit: Path | None = None) -> Path | None:
    """Locate the config file: explicit path, env var, then default locations."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit))  # tolerate str callers of the public API
    env_path = os.environ.get(ENV_PREFIX + "CONFIG")
    if env_path:
        candidates.append(Path(env_path))
    candidates.extend(DEFAULT_CONFIG_PATHS)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    if explicit is not None:
        raise ConfigError(f"config file not found: {explicit}")
    return None


def _apply_env_overrides(config: AppConfig, env: Mapping[str, str]) -> AppConfig:
    device_changes: dict[str, Any] = {}
    if env.get(ENV_PREFIX + "MAC"):
        device_changes["mac"] = env[ENV_PREFIX + "MAC"]
    if ENV_PREFIX + "NAME_PREFIX" in env:
        device_changes["name_prefix"] = env[ENV_PREFIX + "NAME_PREFIX"]
    if ENV_PREFIX + "LAYOUT" in env:
        device_changes["layout"] = _as_layout(
            {"LAYOUT": env[ENV_PREFIX + "LAYOUT"]}, "LAYOUT", None
        )

    storage_changes: dict[str, Any] = {}
    for key, attr in (
        ("DB_PATH", "db_path"),
        ("CSV_PATH", "csv_path"),
        ("JSON_PATH", "json_path"),
    ):
        if env.get(ENV_PREFIX + key):
            storage_changes[attr] = Path(env[ENV_PREFIX + key])

    mqtt = config.mqtt
    mqtt_changes: dict[str, Any] = {}
    if mqtt is not None:
        for key, attr, caster in (
            ("MQTT_BROKER", "broker", str),
            ("MQTT_PORT", "port", int),
            ("MQTT_USERNAME", "username", str),
            ("MQTT_PASSWORD", "password", str),
            ("MQTT_TOPIC_PREFIX", "topic_prefix", str),
        ):
            if env.get(ENV_PREFIX + key):
                mqtt_changes[attr] = caster(env[ENV_PREFIX + key])

    log_level = env.get(ENV_PREFIX + "LOG_LEVEL", config.log_level).upper()

    return replace(
        config,
        device=replace(config.device, **device_changes),
        storage=replace(config.storage, **storage_changes),
        mqtt=replace(mqtt, **mqtt_changes) if mqtt is not None else None,
        log_level=log_level,
    )


def load_config(path: Path | None = None, *, env: Mapping[str, str] | None = None) -> AppConfig:
    """Load configuration from TOML file (if any) plus environment overrides."""
    config_path = find_config_file(path)
    data: dict[str, Any] = {}
    if config_path is not None:
        with config_path.open("rb") as handle:
            try:
                data = tomllib.load(handle)
            except tomllib.TOMLDecodeError as error:
                raise ConfigError(f"invalid TOML in {config_path}: {error}") from error

    config = AppConfig(
        device=_device_config(_section(data, "device")),
        scan=_scan_config(_section(data, "scan")),
        storage=_storage_config(_section(data, "storage")),
        mqtt=_mqtt_config(_section(data, "mqtt") if "mqtt" in data else None),
        log_level=_as_str(_section(data, "logging"), "level", "INFO").upper(),
    )
    environment = os.environ if env is None else env
    return _apply_env_overrides(config, environment)
