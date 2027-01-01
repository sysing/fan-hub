#!/usr/bin/env python3
"""
fan-hub.py — all-in-one fan controller for CPU, case and GPU fans, plus
fan-linked RGB brightness for Sapphire Nitro+ cards.

Monitors/controls every hwmon fan channel that exposes a PWM control
(motherboard Super-I/O headers, amdgpu GPU fan), follows per-channel
temperature curves, and scales the Nitro Glow RGB brightness with a
selected fan's RPM via OpenRGB.

Runs as root (hwmon PWM files and /dev/i2c-9 need root). Settings live in
a JSON config file that is hot-reloaded on change, so the GUI can tune
everything live without root.

Safety:
  * manual / curve control never goes below SAFETY_MIN_PERCENT (or the
    channel's min_percent, whichever is higher)
  * original pwmN_enable values are saved to /run/fan-hub/originals.json
    before taking over; they are restored when a channel returns to
    "auto", when the daemon exits cleanly, and after unclean restarts
"""

import glob
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time

# ---- defaults (override via the JSON config file) --------------------
DEFAULT_POLL = 2.0
DEFAULT_RGB = {
    "enabled": True,
    "base_color": "#FF6600",
    "min_percent": 10,
    "max_percent": 100,
    "fixed_percent": 100.0,
    "min_rpm": 0,
    "max_rpm": 3300,
    "override": False,
    "override_color": "#FFFFFF",
    "mode": "Static",
    "min_change": 4,
    "rpm_source": "amdgpu:pwm1",
}
DEFAULT_CURVE = {
    "temp": "k10temp:temp1",
    "min_temp": 45.0,
    "max_temp": 80.0,
    "min_percent": 30.0,
    "max_percent": 100.0,
}
DEFAULT_CHANNELS = {
    "nct6792:pwm1": {
        "label": "CPU fan", "mode": "auto", "manual_percent": 50.0,
        "min_percent": 25.0,
        "curve": {"temp": "k10temp:temp1", "min_temp": 45.0, "max_temp": 80.0,
                  "min_percent": 30.0, "max_percent": 100.0},
    },
    "nct6792:pwm2": {
        "label": "Case fan", "mode": "auto", "manual_percent": 50.0,
        "min_percent": 25.0,
        "curve": {"temp": "k10temp:temp1", "min_temp": 45.0, "max_temp": 80.0,
                  "min_percent": 30.0, "max_percent": 100.0},
    },
    "amdgpu:pwm1": {
        "label": "GPU fan", "mode": "auto", "manual_percent": 50.0,
        "min_percent": 25.0,
        "curve": {"temp": "amdgpu:temp1", "min_temp": 50.0, "max_temp": 85.0,
                  "min_percent": 30.0, "max_percent": 100.0},
    },
}
SAFETY_MIN_PERCENT = 20.0
ORIG_FILE = "/run/fan-hub/originals.json"
CONFIG_FILE = os.environ.get(
    "FAN_HUB_CONFIG",
    os.path.join(os.path.expanduser("~"), ".config", "fan-hub", "config.json"),
)
DEVICE_MATCH = "Nitro"
SERVER_ADDR = "localhost:6742"


# ---- small helpers ---------------------------------------------------
def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)

def read_str(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None

def read_int(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None

def write_val(path, value):
    with open(path, "w") as f:
        f.write(str(value))

def parse_hex(color, fallback="#FFFFFF"):
    try:
        s = str(color).strip().lstrip("#")
        if len(s) != 6:
            raise ValueError
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, TypeError):
        return parse_hex(fallback, (255, 255, 255))


# ---- hardware discovery ----------------------------------------------
def discover(root="/sys/class/hwmon"):
    """Return (channels, temps) discovered under *root*."""
    chans, temps = {}, {}
    for h in sorted(glob.glob(os.path.join(root, "hwmon*"))):
        name = read_str(os.path.join(h, "name"))
        if not name:
            continue
        for path in sorted(glob.glob(os.path.join(h, "fan*_input"))):
            m = re.search(r"fan(\d+)_input$", path)
            if not m:
                continue
            idx = m.group(1)
            pwm = os.path.join(h, f"pwm{idx}")
            enable = pwm + "_enable"
            if not (os.path.exists(pwm) and os.path.exists(enable)):
                continue
            rpm = read_int(path)
            # unused motherboard headers report 0 RPM; keep amdgpu always
            # (GPU fan may legitimately be in zero-RPM mode)
            if name != "amdgpu" and not rpm:
                continue
            chans[f"{name}:pwm{idx}"] = {
                "id": f"{name}:pwm{idx}",
                "name": name,
                "hwmon": h,
                "idx": idx,
                "fan_path": path,
                "pwm_path": pwm,
                "enable_path": enable,
                "pwm_max": read_int(pwm + "_max") or 255,
                "fan_max": read_int(path.replace("_input", "_max")),
                "rpm": rpm,
            }
        for path in sorted(glob.glob(os.path.join(h, "temp*_input"))):
            m = re.search(r"temp(\d+)_input$", path)
            if not m:
                continue
            idx = m.group(1)
            val = read_int(path)
            if val is None or val < -40000 or val > 150000:
                continue
            label = read_str(os.path.join(h, f"temp{idx}_label")) or f"temp{idx}"
            tid = f"{name}:temp{idx}"
            temps[tid] = {
                "id": tid, "name": name, "label": label,
                "value": val / 1000.0, "path": path,
            }
    return chans, temps


# ---- config ----------------------------------------------------------
def default_config():
    return {
        "poll_interval": DEFAULT_POLL,
        "rgb": json.loads(json.dumps(DEFAULT_RGB)),
        "channels": json.loads(json.dumps(DEFAULT_CHANNELS)),
    }

def _deep_merge(base, override):
    out = json.loads(json.dumps(base))
    if not isinstance(override, dict):
        return out
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out

def normalise_config(cfg):
    base = default_config()
    merged = base
    if isinstance(cfg, dict):
        if "poll_interval" in cfg:
            merged["poll_interval"] = cfg["poll_interval"]
        if isinstance(cfg.get("rgb"), dict):
            merged["rgb"] = _deep_merge(base["rgb"], cfg["rgb"])
        if isinstance(cfg.get("channels"), dict):
            for cid, c in cfg["channels"].items():
                if not isinstance(c, dict):
                    continue
                template = base["channels"].get(cid, {
                    "label": cid, "mode": "auto", "manual_percent": 50.0,
                    "min_percent": 25.0, "curve": dict(DEFAULT_CURVE),
                })
                merged["channels"][cid] = _deep_merge(template, c)
    # sanitise numbers
    try:
        merged["poll_interval"] = max(0.5, min(30.0, float(merged["poll_interval"])))
    except (TypeError, ValueError):
        merged["poll_interval"] = DEFAULT_POLL
    rgb = merged["rgb"]
    for key, lo, hi in (("min_percent", 0, 100), ("max_percent", 0, 100),
                        ("fixed_percent", 0, 100),
                        ("min_rpm", 0, 100000), ("max_rpm", 1, 100000),
                        ("min_change", 0, 100)):
        try:
            rgb[key] = max(lo, min(hi, float(rgb[key])))
        except (TypeError, ValueError):
            rgb[key] = DEFAULT_RGB[key]
    for c in merged["channels"].values():
        if c.get("mode") not in ("auto", "manual", "curve"):
            c["mode"] = "auto"
        for key, lo, hi in (("manual_percent", 0, 100), ("min_percent", 0, 100)):
            try:
                c[key] = max(lo, min(hi, float(c.get(key, 50.0))))
            except (TypeError, ValueError):
                c[key] = 50.0
        cv = c.get("curve")
        if not isinstance(cv, dict):
            cv = c["curve"] = dict(DEFAULT_CURVE)
        for key, lo, hi in (("min_temp", -20, 150), ("max_temp", -20, 150),
                            ("min_percent", 0, 100), ("max_percent", 0, 100)):
            try:
                cv[key] = max(lo, min(hi, float(cv.get(key, DEFAULT_CURVE[key]))))
            except (TypeError, ValueError):
                cv[key] = DEFAULT_CURVE[key]
    return merged

def load_config():
    try:
        with open(CONFIG_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = None
    except (OSError, ValueError) as e:
        log(f"warning: could not read {CONFIG_FILE}: {e}; using defaults")
        data = None
    return normalise_config(data or {})

def config_mtime():
    try:
        return os.stat(CONFIG_FILE).st_mtime
    except OSError:
        return None


# ---- RGB (OpenRGB) ---------------------------------------------------
def percent_for_rpm(rpm, rgb):
    if rpm is None:
        return rgb["min_percent"]
    lo, hi = rgb["min_rpm"], rgb["max_rpm"]
    if hi <= lo:
        hi = lo + 1
    ratio = max(0.0, min(1.0, (rpm - lo) / (hi - lo)))
    return rgb["min_percent"] + (rgb["max_percent"] - rgb["min_percent"]) * ratio

def scaled_color(base_hex, pct):
    r, g, b = parse_hex(base_hex, "#FFFFFF")
    s = max(0.0, min(100.0, pct)) / 100.0
    return f"{round(r * s):02X}{round(g * s):02X}{round(b * s):02X}"

def rgb_target(rgb, rpm):
    if rgb.get("override"):
        c = "".join(f"{v:02X}" for v in parse_hex(rgb["override_color"], "#FFFFFF"))
        return 100.0, c
    if not rgb.get("enabled", True):
        # sync off: apply a fixed brightness to the base colour
        pct = max(0.0, min(100.0, float(rgb.get("fixed_percent", 100.0))))
        return pct, scaled_color(rgb["base_color"], pct)
    pct = percent_for_rpm(rpm, rgb)
    step = float(rgb.get("min_change") or 0)
    if step > 0:
        pct = max(0.0, min(100.0, round(pct / step) * step))
    return pct, scaled_color(rgb["base_color"], pct)

class OpenRGBServer:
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

    def port_open(self):
        host, port = SERVER_ADDR.rsplit(":", 1)
        try:
            with socket.create_connection((host, int(port)), timeout=1):
                return True
        except OSError:
            return False

    def wait_ready(self, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.port_open():
                return True
            if self.proc is not None and self.proc.poll() is not None:
                return False
            time.sleep(0.25)
        return False

    def ensure(self):
        if self.proc is not None and self.proc.poll() is not None:
            self.proc = None
        if self.proc is None:
            # reuse an already-running SDK server (e.g. orphan or user's own)
            if self.port_open():
                return True
            self.start()
            if not self.wait_ready():
                log("warning: openrgb server did not become ready")
                return False
        return True

def apply_rgb(color, mode):
    # brightness 0% -> use the controller's dedicated Off mode
    if color == "000000" and mode not in ("", None):
        mode = "Off"
    r = subprocess.run(
        ["openrgb", "--client", SERVER_ADDR,
         "-d", DEVICE_MATCH, "-m", mode, "-c", color],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
    )
    return r.returncode == 0


# ---- fan control -----------------------------------------------------
class FanController:
    def __init__(self):
        self.originals = self._load_originals()
        self.warned = {}

    def _load_originals(self):
        try:
            with open(ORIG_FILE) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_originals(self):
        try:
            os.makedirs(os.path.dirname(ORIG_FILE), exist_ok=True)
            if self.originals:
                tmp = ORIG_FILE + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.originals, f)
                os.replace(tmp, ORIG_FILE)
            elif os.path.exists(ORIG_FILE):
                os.remove(ORIG_FILE)
        except OSError as e:
            log(f"warning: cannot write {ORIG_FILE}: {e}")

    def restore(self, cid, ch, reason="auto"):
        if cid not in self.originals:
            return
        val = self.originals.pop(cid)
        if ch is not None:
            try:
                write_val(ch["enable_path"], val)
                log(f"{cid}: restored hardware control (enable={val}) [{reason}]")
            except OSError as e:
                log(f"warning: restore {cid} failed: {e}")
        self._save_originals()

    def restore_all(self, chans):
        for cid in list(self.originals):
            self.restore(cid, chans.get(cid), reason="shutdown")

    def warn(self, cid, msg):
        now = time.monotonic()
        if now - self.warned.get(cid, 0) > 60:
            self.warned[cid] = now
            log(msg)

    def apply(self, ch, ccfg, temps):
        cid = ch["id"]
        mode = ccfg.get("mode", "auto")
        if mode == "auto":
            if cid in self.originals:
                self.restore(cid, ch)
            return

        floor = max(SAFETY_MIN_PERCENT, float(ccfg.get("min_percent", SAFETY_MIN_PERCENT)))
        if mode == "manual":
            pct = max(floor, min(100.0, float(ccfg.get("manual_percent", 50.0))))
        else:  # curve
            cv = ccfg.get("curve", {})
            tid = cv.get("temp")
            tinfo = temps.get(tid)
            if tinfo is None:
                self.warn(cid, f"{cid}: curve temp source '{tid}' unavailable; skipping")
                return
            lo, hi = float(cv.get("min_temp", 45.0)), float(cv.get("max_temp", 80.0))
            if hi <= lo:
                hi = lo + 1
            ratio = max(0.0, min(1.0, (tinfo["value"] - lo) / (hi - lo)))
            mn = float(cv.get("min_percent", floor))
            mx = float(cv.get("max_percent", 100.0))
            pct = max(floor, min(100.0, mn + (mx - mn) * ratio))

        # start taking over from hardware control (remember original mode)
        if cid not in self.originals:
            cur = read_int(ch["enable_path"])
            self.originals[cid] = cur if cur is not None else 2
            self._save_originals()
            log(f"{cid}: taking manual control (original enable={self.originals[cid]})")

        raw = int(round(pct * ch["pwm_max"] / 100.0))
        try:
            if read_int(ch["enable_path"]) != 1:
                write_val(ch["enable_path"], 1)
            if read_int(ch["pwm_path"]) != raw:
                write_val(ch["pwm_path"], raw)
                log(f"{cid}: {pct:.0f}% -> pwm {raw}/{ch['pwm_max']} ({mode})")
        except OSError as e:
            self.warn(cid, f"{cid}: write failed: {e}")


# ---- main ------------------------------------------------------------
def init_config(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump(default_config(), f, indent=2)
    print(f"wrote default config to {path}")

def main():
    if "--init-config" in sys.argv:
        i = sys.argv.index("--init-config")
        path = sys.argv[i + 1] if len(sys.argv) > i + 1 else CONFIG_FILE
        init_config(path)
        return

    chans, temps = discover()
    if not chans:
        log("warning: no controllable fan channels found")

    cfg = load_config()
    mtime = config_mtime()
    log(f"config: {CONFIG_FILE}")
    log("channels: " + (", ".join(f"{cid} ({c.get('mode','auto')})"
                                 for cid, c in cfg["channels"].items()) or "none"))
    if cfg["channels"]:
        pass

    controller = FanController()
    server = OpenRGBServer()

    def shutdown(*_):
        try:
            c, _t = discover()
            controller.restore_all(c or chans)
        finally:
            server.stop()
            sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    last_color = None
    while True:
        # hot-reload config
        new_mtime = config_mtime()
        if new_mtime != mtime:
            mtime = new_mtime
            cfg = load_config()
            last_color = None
            log(f"config reloaded: poll={cfg['poll_interval']}s rgb="
                f"{'on' if cfg['rgb'].get('enabled') else 'off'} "
                f"channels={len(cfg['channels'])}")

        chans, temps = discover()

        # fans
        for cid, ccfg in cfg["channels"].items():
            ch = chans.get(cid)
            if ch is None:
                continue
            controller.apply(ch, ccfg, temps)
        # restore any channel we took over that is no longer configured
        for cid in list(controller.originals):
            if cid not in cfg["channels"] or cfg["channels"][cid].get("mode") == "auto":
                controller.restore(cid, chans.get(cid), reason="config")

        # GPU RGB brightness (RPM-linked curve or fixed brightness)
        rgb = cfg["rgb"]
        source = rgb.get("rpm_source")
        ch = chans.get(source)
        if ch is None and chans:
            ch = next(iter(chans.values()))
        rpm = ch["rpm"] if ch else None
        pct, color = rgb_target(rgb, rpm)
        if color != last_color:
            if server.ensure() and apply_rgb(color, rgb.get("mode", "Static")):
                if rgb.get("enabled", True):
                    log(f"rgb: fan {rpm} RPM -> {pct:.0f}% -> #{color}")
                else:
                    log(f"rgb: fixed {pct:.0f}% -> #{color}")
                last_color = color
            else:
                log(f"warning: rgb update failed (#{color}), retrying")
                time.sleep(1.0)
                continue

        time.sleep(cfg["poll_interval"])


if __name__ == "__main__":
    main()
