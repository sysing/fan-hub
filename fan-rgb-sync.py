#!/usr/bin/env python3
"""
fan-rgb-sync.py — scale the Sapphire Nitro+ (Radeon RX 6700 XT) RGB
brightness with the GPU fan RPM, via OpenRGB.

Runs as root (needs /dev/i2c-9 access for the Nitro Glow controller).
Spawns `openrgb --server` itself so each update only costs a localhost
client round-trip (~1 s) instead of a full hardware re-detection (~5 s).

Settings are read from a JSON config file (see DEFAULT_CONFIG below) and
hot-reloaded when the file changes, so the GUI can tune everything live.
"""

import glob
import json
import os
import signal
import socket
import subprocess
import sys
import time

# ---- defaults (override via the JSON config file) --------------------
DEFAULT_CONFIG = {
    "enabled": True,             # master switch for fan-linked brightness
    "base_color": "#FF6600",     # colour at max fan speed
    "min_percent": 10,           # brightness at or below min_rpm
    "max_percent": 100,          # brightness at or above max_rpm
    "min_rpm": 0,                # RPM mapped to min_percent
    "max_rpm": 3300,             # RPM mapped to max_percent
    "override": False,           # ignore RPM curve, use fixed override_color
    "override_color": "#FFFFFF", # colour used while override is on
    "mode": "Static",            # OpenRGB lighting mode
    "update_period": 2.0,        # seconds between fan samples
    "min_change": 4,             # brightness step size (%), also deadband
}
CONFIG_FILE = os.environ.get(
    "FAN_RGB_CONFIG",
    os.path.join(os.path.expanduser("~"), ".config", "fan-rgb-sync", "config.json"),
)
DEVICE_MATCH = "Nitro"
SERVER_ADDR = "localhost:6742"
# ---------------------------------------------------------------------

def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)

def parse_hex(color, fallback):
    """Accepts '#RRGGBB' or 'RRGGBB', returns (r, g, b) ints."""
    try:
        s = str(color).strip().lstrip("#")
        if len(s) != 6:
            raise ValueError
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, TypeError):
        return parse_hex(fallback, (255, 255, 255))

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in cfg:
                if key in data:
                    cfg[key] = data[key]
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log(f"warning: could not read {CONFIG_FILE}: {e}; using defaults")
    # sanitise numeric fields
    for key, lo, hi in (("min_percent", 0, 100), ("max_percent", 0, 100),
                        ("min_rpm", 0, 100000), ("max_rpm", 1, 100000),
                        ("update_period", 0.25, 60), ("min_change", 0, 100)):
        try:
            cfg[key] = max(lo, min(hi, float(cfg[key])))
        except (TypeError, ValueError):
            cfg[key] = DEFAULT_CONFIG[key]
    return cfg

def find_amdgpu_hwmon():
    """Locate the amdgpu hwmon directory (where fan1_input lives)."""
    for h in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        try:
            if open(os.path.join(h, "name")).read().strip() == "amdgpu":
                return h
        except OSError:
            continue
    return None

def read_int(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None

def percent_for_rpm(rpm, cfg):
    """Map fan RPM to a brightness percentage using the config curve."""
    if rpm is None:
        return cfg["min_percent"]
    lo, hi = cfg["min_rpm"], cfg["max_rpm"]
    if hi <= lo:
        hi = lo + 1
    ratio = max(0.0, min(1.0, (rpm - lo) / (hi - lo)))
    return cfg["min_percent"] + (cfg["max_percent"] - cfg["min_percent"]) * ratio

def scaled_color(base_hex, pct):
    r, g, b = parse_hex(base_hex, "#FFFFFF")
    s = max(0.0, min(100.0, pct)) / 100.0
    return f"{round(r * s):02X}{round(g * s):02X}{round(b * s):02X}"

def target_for(cfg, rpm):
    """Returns (percent, 'RRGGBB') for the given RPM and config."""
    if cfg.get("override"):
        c = "".join(f"{v:02X}" for v in parse_hex(cfg["override_color"], "#FFFFFF"))
        return 100.0, c
    pct = percent_for_rpm(rpm, cfg)
    # quantise brightness to fixed steps so fan jitter does not cause
    # a stream of tiny i2c updates
    step = float(cfg.get("min_change") or 0)
    if step > 0:
        pct = round(pct / step) * step
        pct = max(0.0, min(100.0, pct))
    return pct, scaled_color(cfg["base_color"], pct)

class Server:
    def __init__(self):
        self.proc = None

    def start(self):
        if self.proc is None or self.proc.poll() is not None:
            log("starting openrgb --server")
            self.proc = subprocess.Popen(
                ["openrgb", "--server", "--noautoconnect"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def wait_ready(self, timeout=15.0):
        """Block until the SDK server accepts connections on its port."""
        host, port = SERVER_ADDR.rsplit(":", 1)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((host, int(port)), timeout=1):
                    return True
            except OSError:
                if self.proc is not None and self.proc.poll() is not None:
                    return False
                time.sleep(0.25)
        return False

    def ensure(self):
        if self.proc is None or self.proc.poll() is not None:
            self.start()
            if not self.wait_ready():
                log("warning: openrgb server did not become ready")
                return False
        return True

def apply_color(color, mode):
    r = subprocess.run(
        ["openrgb", "--client", SERVER_ADDR,
         "-d", DEVICE_MATCH, "-m", mode, "-c", color],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
    )
    return r.returncode == 0

def config_mtime():
    try:
        return os.stat(CONFIG_FILE).st_mtime
    except OSError:
        return None

def main():
    hwmon = find_amdgpu_hwmon()
    if not hwmon:
        log("error: amdgpu hwmon not found")
        sys.exit(1)

    fan_path = os.path.join(hwmon, "fan1_input")
    log(f"using {hwmon} (config: {CONFIG_FILE})")

    cfg = load_config()
    mtime = config_mtime()
    log(f"config loaded: base={cfg['base_color']} {cfg['min_percent']:.0f}%-"
        f"{cfg['max_percent']:.0f}% over {cfg['min_rpm']:.0f}-{cfg['max_rpm']:.0f} RPM")

    srv = Server()
    srv.start()

    def shutdown(*_):
        srv.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    last_pct = None
    last_color = None
    while True:
        # hot-reload config if the GUI (or anyone) changed it
        new_mtime = config_mtime()
        if new_mtime != mtime:
            mtime = new_mtime
            cfg = load_config()
            log(f"config reloaded: base={cfg['base_color']} {cfg['min_percent']:.0f}%-"
                f"{cfg['max_percent']:.0f}% over {cfg['min_rpm']:.0f}-{cfg['max_rpm']:.0f} RPM"
                f" enabled={cfg['enabled']} override={cfg['override']}")
            last_pct = None  # force resend under the new settings

        if cfg.get("enabled"):
            rpm = read_int(fan_path)
            pct, color = target_for(cfg, rpm)
            if last_color is None or color != last_color:
                if not srv.ensure():
                    last_pct = None
                    time.sleep(1.0)
                    continue
                if apply_color(color, cfg["mode"]):
                    log(f"fan {rpm} RPM -> {pct:.0f}% -> #{color}")
                    last_pct, last_color = pct, color
                else:
                    log(f"warning: update failed (fan {rpm} RPM, #{color}), retrying")
                    last_pct = None

        time.sleep(cfg["update_period"])

if __name__ == "__main__":
    main()
