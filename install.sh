#!/usr/bin/env bash
# Install fan-rgb-sync (daemon + GUI) as a systemd service. Run as root:
#   sudo ./install.sh
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "error: run as root (sudo ./install.sh)" >&2
    exit 1
fi

# Dependencies
command -v openrgb >/dev/null || {
    echo "error: openrgb not found. Install it first (e.g. sudo pacman -S openrgb)" >&2
    exit 1
}
command -v python3 >/dev/null || {
    echo "error: python3 not found" >&2
    exit 1
}

# Config lives in the invoking user's home so the GUI can edit it without root.
TARGET_USER="${SUDO_USER:-$USER}"
if [[ "$TARGET_USER" == "root" ]]; then
    CONFIG_FILE="/etc/fan-rgb-sync/config.json"
else
    TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
    CONFIG_FILE="${TARGET_HOME}/.config/fan-rgb-sync/config.json"
fi
echo "=> config file: $CONFIG_FILE"

# SteamOS ships a read-only rootfs; unlock it if the tool is available.
RESTORE_READONLY=0
if command -v steamos-readonly >/dev/null && [[ "$(steamos-readonly status 2>/dev/null)" == "enabled" ]]; then
    echo "=> unlocking SteamOS read-only rootfs"
    steamos-readonly disable
    RESTORE_READONLY=1
fi

echo "=> installing /usr/local/bin/fan-rgb-sync.py and /usr/local/bin/fan-rgb-sync-gui.py"
install -Dm755 fan-rgb-sync.py /usr/local/bin/fan-rgb-sync.py
install -Dm755 fan-rgb-sync-gui.py /usr/local/bin/fan-rgb-sync-gui.py
ln -sf fan-rgb-sync-gui.py /usr/local/bin/fan-rgb-sync-gui

echo "=> installing systemd unit"
sed "s|@CONFIG_FILE@|${CONFIG_FILE}|g" fan-rgb-sync.service \
    | install -Dm644 /dev/stdin /etc/systemd/system/fan-rgb-sync.service

echo "=> installing desktop entry"
install -Dm644 fan-rgb-sync-gui.desktop /usr/share/applications/fan-rgb-sync-gui.desktop

if [[ ! -f "$CONFIG_FILE" ]]; then
    echo "=> creating default config"
    install -d -m755 "$(dirname "$CONFIG_FILE")"
    python3 - "$CONFIG_FILE" <<'PY'
import json, sys
cfg = {
    "enabled": True,
    "base_color": "#FF6600",
    "min_percent": 10,
    "max_percent": 100,
    "min_rpm": 0,
    "max_rpm": 3300,
    "override": False,
    "override_color": "#FFFFFF",
    "mode": "Static",
    "update_period": 1.0,
    "min_change": 2,
}
with open(sys.argv[1], "w") as f:
    json.dump(cfg, f, indent=2)
PY
    if [[ "$TARGET_USER" != "root" ]]; then
        chown "$TARGET_USER":"$TARGET_USER" "$CONFIG_FILE"
        chown "$TARGET_USER":"$TARGET_USER" "$(dirname "$CONFIG_FILE")"
    fi
fi

systemctl daemon-reload
systemctl enable --now fan-rgb-sync.service
systemctl restart fan-rgb-sync.service

if [[ "$RESTORE_READONLY" == "1" ]]; then
    echo "=> re-locking SteamOS read-only rootfs"
    steamos-readonly enable
fi

echo
echo "Installed and started. Check logs with:"
echo "  journalctl -u fan-rgb-sync -f"
echo "Launch the GUI with:"
echo "  fan-rgb-sync-gui    (or find 'Nitro RGB Fan Sync' in your app launcher)"
