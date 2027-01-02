#!/usr/bin/env bash
# Install Fan Hub (daemon + GUI). Run as root:
#   sudo ./install.sh
# Upgrades from the old fan-rgb-sync install if present.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "error: run as root (sudo ./install.sh)" >&2
    exit 1
fi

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
    CONFIG_FILE="/etc/fan-hub/config.json"
    OLD_CONFIG=""
else
    TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
    CONFIG_FILE="${TARGET_HOME}/.config/fan-hub/config.json"
    OLD_CONFIG="${TARGET_HOME}/.config/fan-rgb-sync/config.json"
fi
echo "=> config file: $CONFIG_FILE"

# SteamOS ships a read-only rootfs; unlock it if the tool is available.
RESTORE_READONLY=0
if command -v steamos-readonly >/dev/null && [[ "$(steamos-readonly status 2>/dev/null)" == "enabled" ]]; then
    echo "=> unlocking SteamOS read-only rootfs"
    steamos-readonly disable
    RESTORE_READONLY=1
fi

# --- remove legacy fan-rgb-sync install (if any) ---------------------
if systemctl list-unit-files 2>/dev/null | grep -q '^fan-rgb-sync\.service'; then
    echo "=> removing legacy fan-rgb-sync service"
    systemctl disable --now fan-rgb-sync.service >/dev/null 2>&1 || true
fi
rm -f /etc/systemd/system/fan-rgb-sync.service \
      /usr/local/bin/fan-rgb-sync.py /usr/local/bin/fan-rgb-sync-gui.py \
      /usr/local/bin/fan-rgb-sync-gui \
      /usr/share/applications/fan-rgb-sync-gui.desktop \
      /usr/share/icons/hicolor/scalable/apps/fan-rgb-sync.svg \
      /usr/share/icons/hicolor/256x256/apps/fan-rgb-sync.png 2>/dev/null || true

# --- install new -----------------------------------------------------
echo "=> installing fan-hub, fan-hub-gui and fan-hub-widget to /usr/local/bin"
install -Dm755 fan-hub.py /usr/local/bin/fan-hub.py
install -Dm755 fan-hub-gui.py /usr/local/bin/fan-hub-gui.py
install -Dm755 fan-hub-widget.py /usr/local/bin/fan-hub-widget.py
ln -sf fan-hub-gui.py /usr/local/bin/fan-hub-gui
ln -sf fan-hub-widget.py /usr/local/bin/fan-hub-widget

echo "=> installing systemd unit"
sed "s|@CONFIG_FILE@|${CONFIG_FILE}|g" fan-hub.service \
    | install -Dm644 /dev/stdin /etc/systemd/system/fan-hub.service

echo "=> installing desktop entry and icons"
install -Dm644 fan-hub-gui.desktop /usr/share/applications/fan-hub-gui.desktop
install -Dm644 fan-hub-widget.desktop /usr/share/applications/fan-hub-widget.desktop
install -Dm644 icons/fan-hub.svg /usr/share/icons/hicolor/scalable/apps/fan-hub.svg
install -Dm644 icons/fan-hub.png /usr/share/icons/hicolor/256x256/apps/fan-hub.png
install -Dm644 icons/fan-hub-cpu.svg icons/fan-hub-cpu.png /usr/share/fan-hub/icons/ 2>/dev/null || {
    install -d /usr/share/fan-hub/icons
    install -m644 icons/fan-hub-cpu.svg icons/fan-hub-cpu.png /usr/share/fan-hub/icons/
}
install -m644 icons/fan-hub-gpu.svg icons/fan-hub-gpu.png /usr/share/fan-hub/icons/
gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
update-desktop-database /usr/share/applications >/dev/null 2>&1 || true

if [[ ! -f "$CONFIG_FILE" ]]; then
    echo "=> creating default config"
    /usr/local/bin/fan-hub.py --init-config "$CONFIG_FILE"
    if [[ -n "$OLD_CONFIG" && -f "$OLD_CONFIG" ]]; then
        echo "=> migrating settings from legacy fan-rgb-sync config"
        python3 - "$CONFIG_FILE" "$OLD_CONFIG" <<'PY'
import json, sys
new_path, old_path = sys.argv[1], sys.argv[2]
with open(new_path) as f:
    cfg = json.load(f)
try:
    with open(old_path) as f:
        old = json.load(f)
except (OSError, ValueError):
    old = {}
if isinstance(old, dict):
    rgb = cfg["rgb"]
    for key, value in old.items():
        if key in rgb and key not in ("rpm_source",):
            rgb[key] = value
with open(new_path, "w") as f:
    json.dump(cfg, f, indent=2)
print("migrated:", {k: cfg["rgb"][k] for k in ("base_color", "min_percent", "max_percent") if k in cfg["rgb"]})
PY
    fi
    if [[ "$TARGET_USER" != "root" ]]; then
        chown -R "$TARGET_USER":"$TARGET_USER" "$(dirname "$CONFIG_FILE")"
    fi
fi

systemctl daemon-reload
systemctl enable --now fan-hub.service
systemctl restart fan-hub.service

if [[ "$RESTORE_READONLY" == "1" ]]; then
    echo "=> re-locking SteamOS read-only rootfs"
    steamos-readonly enable
fi

echo
echo "Installed and started."
echo "  Logs:  journalctl -u fan-hub -f"
echo "  GUI:   fan-hub-gui    (or launch 'Fan Hub' from your app launcher)"
echo "  Widget: fan-hub-widget (or 'Fan Hub Widget'; display-only with an Edit button)"
