#!/usr/bin/env bash
# Install microlife-sync as a systemd service on Raspberry Pi OS (Bookworm).
#
# Usage (from a checkout of this repository):
#   sudo ./deploy/install.sh             # base install
#   MQTT=1 sudo -E ./deploy/install.sh   # with MQTT support (aiomqtt)
#
# Steps:
#   1. verify Python >= 3.10; install bluez / python3-venv if missing
#   2. create a virtualenv in /opt/microlife-sync and install the package
#   3. create /var/lib/microlife-sync (SQLite + CSV/JSON exports)
#   4. seed /etc/microlife-sync/config.toml from deploy/config.toml.example
#   5. install deploy/microlife-sync.service, enable and start it
#
# Safe to re-run: an existing config and data directory are never touched.
set -euo pipefail

PREFIX=/opt/microlife-sync
DATA_DIR=/var/lib/microlife-sync
CONFIG_DIR=/etc/microlife-sync
SERVICE=microlife-sync
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
    echo "Please run as root:  sudo $0" >&2
    exit 1
fi

echo "==> Checking prerequisites"
command -v python3 >/dev/null 2>&1 || {
    echo "python3 not found.  Install:  sudo apt install -y python3 python3-venv" >&2
    exit 1
}
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || {
    echo "Python >= 3.10 required (bleak 3.x). Raspberry Pi OS Bookworm ships 3.11." >&2
    exit 1
}
if ! dpkg -s bluez >/dev/null 2>&1 || ! dpkg -s python3-venv >/dev/null 2>&1; then
    apt-get update
    apt-get install -y bluez python3-venv
fi
systemctl enable --now bluetooth >/dev/null 2>&1 || true

echo "==> Installing package into $PREFIX"
mkdir -p "$PREFIX"
python3 -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install --upgrade pip
if [[ "${MQTT:-0}" == "1" ]]; then
    "$PREFIX/venv/bin/pip" install "$REPO_DIR[mqtt]"
else
    "$PREFIX/venv/bin/pip" install "$REPO_DIR"
fi

echo "==> Preparing data and config directories"
install -d -m 755 "$DATA_DIR"
install -d -m 755 "$CONFIG_DIR"
if [[ ! -f "$CONFIG_DIR/config.toml" ]]; then
    install -m 640 "$REPO_DIR/deploy/config.toml.example" "$CONFIG_DIR/config.toml"
    echo "    created $CONFIG_DIR/config.toml — edit it (device MAC, paths, MQTT)"
else
    echo "    keeping existing $CONFIG_DIR/config.toml"
fi

echo "==> Installing systemd unit"
install -m 644 "$REPO_DIR/deploy/$SERVICE.service" "/etc/systemd/system/$SERVICE.service"
systemctl daemon-reload
systemctl enable --now "$SERVICE"

echo
echo "Done. Useful commands:"
echo "  systemctl status $SERVICE"
echo "  journalctl -u $SERVICE -f"
echo "  $PREFIX/venv/bin/microlife-sync scan"
echo "  $PREFIX/venv/bin/microlife-sync sync --once"
echo "  $PREFIX/venv/bin/microlife-sync list --last 5"