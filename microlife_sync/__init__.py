"""microlife-sync: monitor and sync Microlife BP B6 Connect blood pressure monitors.

Downloads measurements over Bluetooth LE on a Raspberry Pi (bare metal or Docker),
stores them in SQLite with CSV/JSON export, and optionally publishes them via MQTT.
"""

from __future__ import annotations

__version__ = "0.3.2"
