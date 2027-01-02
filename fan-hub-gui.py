#!/usr/bin/env python3
"""
fan-hub-gui.py — modern control panel for Fan Hub.

Tabs:
  * Fans — per-channel (CPU/case/GPU) live RPM, PWM duty, temperature,
           mode selector (Auto / Curve / Manual) and curve/manual controls
  * RGB  — fan-linked RGB brightness for Sapphire Nitro+ cards

Writes the JSON config that the daemon hot-reloads, so changes apply live
without root. Display-only speeds are also available in fan-hub-widget.
"""

import glob
import json
import os
import re
import subprocess
import time
import tkinter as tk
from tkinter import colorchooser, messagebox, ttk

CONFIG_FILE = os.environ.get(
    "FAN_HUB_CONFIG",
    os.path.join(os.path.expanduser("~"), ".config", "fan-hub", "config.json"),
)
SERVICE = "fan-hub"
SAFETY_MIN = 20.0

# palette
BG = "#101218"
CARD = "#191c24"
CARD2 = "#202431"
LINE = "#2a2f3d"
FG = "#eef1f7"
DIM = "#8b93a7"
ACCENT = "#4da6ff"
GOOD = "#4ade80"
WARN = "#fbbf24"
CHANNEL_COLORS = [ACCENT, GOOD, "#ffb84d", "#c46bff", "#ff6b6b"]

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
DEFAULTS = {
    "poll_interval": 2.0,
    "rgb": DEFAULT_RGB,
    "channels": DEFAULT_CHANNELS,
}


# ---------------- helpers ----------------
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


def discover(root="/sys/class/hwmon"):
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
            if name != "amdgpu" and not rpm:
                continue
            chans[f"{name}:pwm{idx}"] = {
                "id": f"{name}:pwm{idx}", "name": name,
                "fan_path": path, "pwm_path": pwm, "enable_path": enable,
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
            temps[tid] = {"id": tid, "name": name, "label": label,
                          "value": val / 1000.0}
    return chans, temps


VENDOR_PREFIXES = (
    "Advanced Micro Devices, Inc. [AMD/ATI] ",
    "Advanced Micro Devices, Inc. [AMD] ",
    "Advanced Micro Devices, Inc. ",
    "NVIDIA Corporation ",
    "Intel Corporation ",
)


def read_cpu_model(path="/proc/cpuinfo"):
    """Return the CPU model string from /proc/cpuinfo."""
    try:
        with open(path) as f:
            for line in f:
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "CPU"


def parse_gpu_model(lspci_output):
    """Extract a tidy GPU name from `lspci` text."""
    for line in (lspci_output or "").splitlines():
        if ("VGA compatible controller" in line
                or "3D controller" in line
                or "Display controller" in line):
            rest = line.split("controller:", 1)[-1].strip()
            rest = re.sub(r"\s*\(rev [0-9a-f]+\)\s*$", "", rest, flags=re.I)
            for prefix in VENDOR_PREFIXES:
                if rest.startswith(prefix):
                    rest = rest[len(prefix):]
                    break
            return rest.strip() or "GPU"
    return ""


def detect_models():
    """Return (cpu_model, gpu_model) strings, cached by the GUI."""
    cpu = read_cpu_model()
    gpu = ""
    try:
        out = subprocess.run(["lspci"], capture_output=True, text=True,
                             timeout=3).stdout
        gpu = parse_gpu_model(out)
    except Exception:
        pass
    if not gpu:
        # fallback: PCI ids from sysfs
        for card in sorted(glob.glob("/sys/class/drm/card[0-9]*/device")):
            try:
                v = open(os.path.join(card, "vendor")).read().strip().replace("0x", "")
                d = open(os.path.join(card, "device")).read().strip().replace("0x", "")
                gpu = f"GPU {v}:{d}"
                break
            except OSError:
                continue
    return cpu, gpu or "GPU"


def cpu_gpu_temp_text(temps):
    """Return single (cpu_text, gpu_text) temps from discover()'s temps dict."""
    def pick(name, wanted):
        for label in wanted:
            for t in temps.values():
                if t.get("name") == name and t.get("label") == label:
                    return f"{t['value']:.0f}°C"
        return ""

    cpu = pick("k10temp", ["Tctl"]) or pick("nct6792", ["CPUTIN"])
    gpu = pick("amdgpu", ["edge", "junction", "mem"])
    return cpu or "—", gpu or "—"


def ellipsize(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def read_cpu_stat(path="/proc/stat"):
    """Read aggregate CPU jiffies from /proc/stat -> (total, idle)."""
    try:
        with open(path) as f:
            parts = f.readline().split()
    except OSError:
        return None
    if not parts or parts[0] != "cpu":
        return None
    try:
        vals = [int(x) for x in parts[1:]]
    except ValueError:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals[:8]) if len(vals) >= 8 else sum(vals)
    return total, idle


def cpu_usage_percent(prev, cur):
    """CPU utilisation % between two /proc/stat samples."""
    if not prev or not cur:
        return None
    dt = cur[0] - prev[0]
    di = cur[1] - prev[1]
    if dt <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * (dt - di) / dt))


def read_gpu_busy():
    """GPU utilisation % from amdgpu's gpu_busy_percent, or None."""
    for path in sorted(glob.glob("/sys/class/drm/card*/device/gpu_busy_percent")):
        try:
            with open(path) as f:
                return max(0, min(100, int(f.read().strip())))
        except (OSError, ValueError):
            continue
    return None


def parse_hex_safe(color, fallback="#FFFFFF"):
    try:
        s = str(color).strip().lstrip("#")
        if len(s) != 6:
            raise ValueError
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, TypeError):
        return parse_hex_safe(fallback, (255, 255, 255))


def rgb_to_hex(rgb):
    return "#%02X%02X%02X" % tuple(max(0, min(255, int(round(v)))) for v in rgb)


def compute_rgb_target(rgb, rpm):
    if rgb.get("override"):
        return 100.0, rgb.get("override_color", "#FFFFFF")
    if not rgb.get("enabled", True):
        pct = max(0.0, min(100.0, float(rgb.get("fixed_percent", 100.0))))
        r, g, b = parse_hex_safe(rgb.get("base_color", "#FF6600"))
        s = pct / 100.0
        return pct, rgb_to_hex((r * s, g * s, b * s))
    min_p, max_p = float(rgb["min_percent"]), float(rgb["max_percent"])
    lo, hi = float(rgb["min_rpm"]), float(rgb["max_rpm"])
    if hi <= lo:
        hi = lo + 1
    ratio = 0.0 if rpm is None else max(0.0, min(1.0, (rpm - lo) / (hi - lo)))
    pct = min_p + (max_p - min_p) * ratio
    step = float(rgb.get("min_change") or 0)
    if step > 0:
        pct = max(0.0, min(100.0, round(pct / step) * step))
    r, g, b = parse_hex_safe(rgb.get("base_color", "#FF6600"))
    s = max(0.0, min(100.0, pct)) / 100.0
    return pct, rgb_to_hex((r * s, g * s, b * s))


# ---------------- custom widgets ----------------
class Slider(tk.Frame):
    """Flat canvas slider with label and value above the track."""

    def __init__(self, parent, text, var, lo, hi, step=1, unit="",
                 accent=ACCENT, on_change=None):
        super().__init__(parent, bg=CARD)
        self.var = var
        self.lo = float(lo)
        self.hi = float(hi)
        self.step = float(step) if step else 0
        self.unit = unit
        self.accent = accent
        self.on_change = on_change
        self.enabled = True

        top = tk.Frame(self, bg=CARD)
        top.pack(fill="x")
        tk.Label(top, text=text, bg=CARD, fg=DIM, font=("Sans", 9)).pack(side="left")
        self.val_lbl = tk.Label(top, text=self._fmt(var.get()), bg=CARD, fg=FG,
                                font=("Sans", 9, "bold"))
        self.val_lbl.pack(side="right")

        self.cv = tk.Canvas(self, height=22, bg=CARD, highlightthickness=0, bd=0)
        self.cv.pack(fill="x", pady=(2, 0))
        self.cv.bind("<Configure>", lambda e: self._draw())
        self.cv.bind("<Button-1>", self._set_from_event)
        self.cv.bind("<B1-Motion>", self._set_from_event)
        self.var.trace_add("write", lambda *a: self._refresh())

    def _fmt(self, v):
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return ""
        if self.unit == "s" or (self.step and self.step < 1):
            return f"{fv:.1f}{self.unit}"
        return f"{int(round(fv))}{self.unit}"

    def _refresh(self):
        self.val_lbl.configure(text=self._fmt(self.var.get()))
        self._draw()

    def _draw(self):
        w = self.cv.winfo_width()
        if w <= 1:
            return
        cv = self.cv
        cv.delete("all")
        try:
            val = float(self.var.get())
        except (TypeError, ValueError):
            val = self.lo
        ratio = 0.0 if self.hi <= self.lo else (val - self.lo) / (self.hi - self.lo)
        ratio = max(0.0, min(1.0, ratio))
        pad, cy = 9, 11
        x0, x1 = pad, w - pad
        x = x0 + ratio * (x1 - x0)
        track = "#2b3040"
        fill = self.accent if self.enabled else "#454b5e"
        thumb = FG if self.enabled else "#5b6175"
        cv.create_line(x0, cy, x1, cy, width=4, capstyle="round", fill=track)
        if ratio > 0.001:
            cv.create_line(x0, cy, max(x0 + 1, x), cy, width=4, capstyle="round",
                           fill=fill)
        cv.create_oval(x - 7, cy - 7, x + 7, cy + 7, fill=thumb, outline="")

    def _set_from_event(self, e):
        if not self.enabled:
            return
        w = self.cv.winfo_width()
        if w <= 1:
            return
        pad = 9
        ratio = max(0.0, min(1.0, (e.x - pad) / max(1, w - 2 * pad)))
        val = self.lo + ratio * (self.hi - self.lo)
        if self.step:
            val = round(val / self.step) * self.step
        val = max(self.lo, min(self.hi, val))
        try:
            cur = float(self.var.get())
        except (TypeError, ValueError):
            cur = None
        if cur is None or abs(cur - val) > 1e-9:
            self.var.set(int(round(val)) if self.step >= 1 else round(val, 2))
            if self.on_change:
                self.on_change()

    def state(self, seq=()):
        self.enabled = "disabled" not in seq
        self.val_lbl.configure(fg=FG if self.enabled else DIM)
        self._draw()


class Toggle(tk.Frame):
    """Pill toggle switch with a text label."""

    def __init__(self, parent, text, var, command=None, accent=ACCENT):
        super().__init__(parent, bg=CARD)
        self.var = var
        self.command = command
        self.accent = accent
        tk.Label(self, text=text, bg=CARD, fg=FG, font=("Sans", 10)).pack(side="left")
        self.cv = tk.Canvas(self, width=40, height=22, bg=CARD,
                            highlightthickness=0, bd=0, cursor="hand2")
        self.cv.pack(side="right", padx=(10, 0))
        for w in (self, self.cv):
            w.bind("<Button-1>", self._toggle)
        self.var.trace_add("write", lambda *a: self._draw())
        self._draw()

    def _draw(self):
        cv = self.cv
        cv.delete("all")
        on = bool(self.var.get())
        track = self.accent if on else "#333a4a"
        cv.create_line(11, 11, 29, 11, width=16, capstyle="round", fill=track)
        kx = 29 if on else 11
        cv.create_oval(kx - 7, 4, kx + 7, 18, fill="#ffffff", outline="")

    def _toggle(self, _e=None):
        self.var.set(not bool(self.var.get()))
        if self.command:
            self.command()


class Segmented(tk.Frame):
    """Segmented control (pill row of options)."""

    def __init__(self, parent, options, var, command=None):
        super().__init__(parent, bg=CARD2, highlightthickness=1,
                         highlightbackground=LINE, bd=0)
        self.var = var
        self.command = command
        self.buttons = {}
        for value, text in options:
            b = tk.Label(self, text=text, bg=CARD2, fg=DIM,
                         font=("Sans", 9, "bold"), padx=11, pady=4,
                         cursor="hand2")
            b.pack(side="left")
            b.bind("<Button-1>", lambda e, v=value: self._select(v))
            self.buttons[value] = b
        self.var.trace_add("write", lambda *a: self.refresh())
        self.refresh()

    def _select(self, value):
        if self.var.get() != value:
            self.var.set(value)
            if self.command:
                self.command()

    def refresh(self):
        cur = self.var.get()
        for val, b in self.buttons.items():
            if val == cur:
                b.configure(bg="#2c3d59", fg="#dceaff")
            else:
                b.configure(bg=CARD2, fg=DIM)


def flat_button(parent, text, command, accent=False, bg=CARD2):
    fg = ACCENT if accent else FG
    b = tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                  activebackground="#2b3040", activeforeground=fg,
                  relief="flat", bd=0, font=("Sans", 9, "bold"),
                  padx=12, pady=5, cursor="hand2", highlightthickness=0)
    return b


# ---------------- app ----------------
class FanHubGui(tk.Tk):
    def __init__(self):
        super().__init__(className="fan-hub-gui")
        self.title("Fan Hub")
        self.configure(bg=BG)
        self._set_window_icon()
        self._style_ttk()

        self._save_job = None
        self._last_svc_poll = 0.0
        self._svc_state = "?"
        self._last_mtime = None
        self.chan_state = {}
        self.vars = {}
        self._active_tab = "fans"

        self.chans, self.temps = discover()
        self.cfg = self.load_config()
        self._last_mtime = self.config_mtime()

        self._build()
        self._tick()

    # -- theme / icon --
    def _style_ttk(self):
        s = ttk.Style(self)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure("Dark.TCombobox", fieldbackground=CARD2, background=CARD2,
                    foreground=FG, arrowcolor=FG, bordercolor=LINE,
                    lightcolor=LINE, darkcolor=LINE, padding=5)
        s.map("Dark.TCombobox",
              fieldbackground=[("readonly", CARD2)],
              foreground=[("readonly", FG)],
              selectbackground=[("readonly", CARD2)],
              selectforeground=[("readonly", FG)])
        self.option_add("*TCombobox*Listbox.background", CARD2)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#000000")

    def _set_window_icon(self):
        script_dir = os.path.dirname(os.path.realpath(__file__))
        for path in (
            "/usr/share/icons/hicolor/256x256/apps/fan-hub.png",
            os.path.join(script_dir, "icons", "fan-hub.png"),
        ):
            if os.path.exists(path):
                try:
                    self._icon_img = tk.PhotoImage(file=path)
                    self.iconphoto(True, self._icon_img)
                    self._header_icon = self._icon_img.subsample(9, 9)
                    return
                except tk.TclError:
                    continue

    def _load_picture(self, paths, subsample=2):
        """Load the first existing PNG as a PhotoImage (kept alive)."""
        script_dir = os.path.dirname(os.path.realpath(__file__))
        candidates = list(paths) + [
            os.path.join(script_dir, "icons", os.path.basename(p)) for p in paths
        ]
        for path in candidates:
            if os.path.exists(path):
                try:
                    img = tk.PhotoImage(file=path)
                    if subsample > 1:
                        img = img.subsample(subsample, subsample)
                    if not hasattr(self, "_pic_refs"):
                        self._pic_refs = []
                    self._pic_refs.append(img)
                    return img
                except tk.TclError:
                    continue
        return None

    # -- config --
    def load_config(self):
        cfg = json.loads(json.dumps(DEFAULTS))
        try:
            with open(CONFIG_FILE) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict):
            try:
                cfg["poll_interval"] = float(data.get("poll_interval", cfg["poll_interval"]))
            except (TypeError, ValueError):
                pass
            rgb = data.get("rgb")
            if isinstance(rgb, dict):
                cfg["rgb"].update({k: v for k, v in rgb.items() if k in DEFAULT_RGB})
            chs = data.get("channels")
            if isinstance(chs, dict):
                for cid, c in chs.items():
                    if not isinstance(c, dict):
                        continue
                    base = json.loads(json.dumps(DEFAULT_CHANNELS.get(
                        cid, {"label": cid, "mode": "auto", "manual_percent": 50.0,
                              "min_percent": 25.0, "curve": DEFAULT_CURVE})))
                    for k, v in c.items():
                        if k == "curve" and isinstance(v, dict):
                            base["curve"].update(v)
                        else:
                            base[k] = v
                    cfg["channels"][cid] = base
        for cid in self.chans:
            if cid not in cfg["channels"]:
                cfg["channels"][cid] = json.loads(json.dumps(DEFAULT_CHANNELS.get(
                    cid, {"label": cid, "mode": "auto", "manual_percent": 50.0,
                          "min_percent": 25.0, "curve": DEFAULT_CURVE})))
        return cfg

    def config_mtime(self):
        try:
            return os.stat(CONFIG_FILE).st_mtime
        except OSError:
            return None

    def _schedule_save(self, *_):
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except Exception:
                pass
        self._save_job = self.after(250, self._apply)

    def _apply(self, *_):
        self._save_job = None
        self.cfg = self._collect()
        try:
            os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.cfg, f, indent=2)
            os.replace(tmp, CONFIG_FILE)
        except OSError as e:
            messagebox.showerror("Save failed", f"Could not write {CONFIG_FILE}:\n{e}")

    def _collect(self):
        cfg = self.cfg
        try:
            cfg["poll_interval"] = float(self.vars["poll_interval"].get())
        except (KeyError, ValueError, tk.TclError):
            pass
        rgb = cfg["rgb"]
        try:
            rgb["enabled"] = bool(self.var_rgb_enabled.get())
            rgb["override"] = bool(self.var_rgb_override.get())
            for k, vk in (("min_percent", "rgb_min_percent"),
                          ("max_percent", "rgb_max_percent"),
                          ("min_rpm", "rgb_min_rpm"),
                          ("max_rpm", "rgb_max_rpm"),
                          ("min_change", "rgb_min_change"),
                          ("fixed_percent", "rgb_fixed_percent")):
                rgb[k] = float(self.vars[vk].get())
            rgb["rpm_source"] = self._disp_to_chan.get(
                self.vars["rpm_source_disp"].get(), rgb.get("rpm_source", "amdgpu:pwm1"))
        except (KeyError, ValueError, tk.TclError):
            pass
        for cid, cs in self.chan_state.items():
            ccfg = cfg["channels"].setdefault(cid, json.loads(json.dumps(
                DEFAULT_CHANNELS.get(cid, {"label": cid, "mode": "auto"}))))
            try:
                ccfg["mode"] = cs["mode_var"].get() or "auto"
                ccfg["manual_percent"] = float(cs["manual_var"].get())
                ccfg["min_percent"] = float(cs["floor_var"].get())
                cv = ccfg.setdefault("curve", dict(DEFAULT_CURVE))
                cv["temp"] = cs["temp_id"][0]
                cv["min_temp"] = float(cs["curve_vars"]["min_temp"].get())
                cv["max_temp"] = float(cs["curve_vars"]["max_temp"].get())
                cv["min_percent"] = float(cs["curve_vars"]["min_percent"].get())
                cv["max_percent"] = float(cs["curve_vars"]["max_percent"].get())
            except (KeyError, ValueError, tk.TclError):
                pass
        return cfg

    # -- header --
    def _build(self):
        outer = tk.Frame(self, bg=BG)
        outer.pack(fill="both", expand=True)

        # header
        head = tk.Frame(outer, bg=BG)
        head.pack(fill="x", padx=16, pady=(14, 8))
        left = tk.Frame(head, bg=BG)
        left.pack(side="left")
        if getattr(self, "_header_icon", None) is not None:
            tk.Label(left, image=self._header_icon, bg=BG).pack(side="left", padx=(0, 8))
        tbox = tk.Frame(left, bg=BG)
        tbox.pack(side="left")
        tk.Label(tbox, text="Fan Hub", bg=BG, fg=FG,
                 font=("Sans", 15, "bold")).pack(anchor="w")
        tk.Label(tbox, text="CPU · case · GPU fans & RGB", bg=BG, fg=DIM,
                 font=("Sans", 9)).pack(anchor="w")

        pill = tk.Frame(head, bg=CARD, highlightthickness=1, highlightbackground=LINE)
        pill.pack(side="right", pady=4)
        self.svc_dot = tk.Canvas(pill, width=10, height=10, bg=CARD,
                                 highlightthickness=0, bd=0)
        self.svc_dot.pack(side="left", padx=(9, 4), pady=5)
        self.lbl_service = tk.Label(pill, text="…", bg=CARD, fg=DIM,
                                    font=("Sans", 9, "bold"))
        self.lbl_service.pack(side="left", padx=(0, 10), pady=4)

        # hardware card: CPU/GPU model + live temps
        self.cpu_model, self.gpu_model = detect_models()
        hw = tk.Frame(outer, bg=CARD, highlightthickness=1,
                      highlightbackground=LINE)
        hw.pack(fill="x", padx=16, pady=(0, 10))
        hw.columnconfigure(0, weight=1, uniform="hw")
        hw.columnconfigure(1, weight=1, uniform="hw")

        def hw_box(parent, col, label, color, model, pic_paths):
            box = tk.Frame(parent, bg=CARD)
            box.grid(row=0, column=col, sticky="ew", padx=12, pady=6)
            box.columnconfigure(1, weight=1)
            pic = self._load_picture(pic_paths, subsample=2)
            if pic is not None:
                tk.Label(box, image=pic, bg=CARD).grid(
                    row=0, column=0, rowspan=2, padx=(0, 8))
            right = tk.Frame(box, bg=CARD)
            right.grid(row=0, column=1, sticky="ew")
            right.columnconfigure(0, weight=1)
            top = tk.Frame(right, bg=CARD)
            top.grid(row=0, column=0, sticky="ew")
            dot = tk.Canvas(top, width=10, height=10, bg=CARD,
                            highlightthickness=0, bd=0)
            dot.pack(side="left", padx=(0, 6))
            dot.create_oval(1, 1, 9, 9, fill=color, outline="")
            tk.Label(top, text=label, bg=CARD, fg=color,
                     font=("Sans", 9, "bold")).pack(side="left")
            use = tk.Label(top, text="", bg=CARD, fg=DIM,
                           font=("Sans", 9))
            use.pack(side="right", padx=(6, 0))
            temp = tk.Label(top, text="—", bg=CARD, fg=FG,
                            font=("Sans", 13, "bold"))
            temp.pack(side="right")
            tk.Label(right, text=ellipsize(model, 30), bg=CARD, fg=DIM,
                     font=("Sans", 9)).grid(row=1, column=0, sticky="w", pady=(1, 0))
            return temp, use

        self.lbl_cpu_temp, self.lbl_cpu_use = hw_box(
            hw, 0, "CPU", CHANNEL_COLORS[0], self.cpu_model,
            ["/usr/share/fan-hub/icons/fan-hub-cpu.png"])
        tk.Frame(hw, bg=LINE, width=1).grid(row=0, column=0, sticky="ns", pady=8)
        self.lbl_gpu_temp, self.lbl_gpu_use = hw_box(
            hw, 1, "GPU", CHANNEL_COLORS[2], self.gpu_model,
            ["/usr/share/fan-hub/icons/fan-hub-gpu.png"])

        # tab bar
        tabbar = tk.Frame(outer, bg=BG)
        tabbar.pack(fill="x", padx=16)
        self.tab_btns = {}
        for key, label in (("fans", "Fans"), ("rgb", "RGB")):
            b = tk.Label(tabbar, text=label, bg=BG, fg=DIM,
                         font=("Sans", 10, "bold"), padx=14, pady=6,
                         cursor="hand2")
            b.pack(side="left", padx=(0, 4))
            b.bind("<Button-1>", lambda e, k=key: self._switch_tab(k))
            self.tab_btns[key] = b
        self.tab_line = tk.Canvas(outer, height=1, bg=LINE, highlightthickness=0, bd=0)
        self.tab_line.pack(fill="x", padx=16)

        # content
        self.content = tk.Frame(outer, bg=BG)
        self.content.pack(fill="both", expand=True, padx=16, pady=(10, 0))
        self.tab_fans = tk.Frame(self.content, bg=BG)
        self.tab_rgb = tk.Frame(self.content, bg=BG)
        self._build_fans_tab()
        self._build_rgb_tab()
        self._switch_tab("fans")

        # footer
        footer = tk.Frame(outer, bg=BG)
        footer.pack(fill="x", padx=16, pady=(8, 14))
        flat_button(footer, "Reload from disk", self._reload).pack(side="left")
        flat_button(footer, "Defaults", self._reset).pack(side="left", padx=(6, 0))
        flat_button(footer, "Quit", self.destroy).pack(side="right")

        self._refresh_service_pill("…")

    def _switch_tab(self, key):
        self._active_tab = key
        self.tab_fans.pack_forget()
        self.tab_rgb.pack_forget()
        (self.tab_fans if key == "fans" else self.tab_rgb).pack(fill="both", expand=True)
        for k, b in self.tab_btns.items():
            if k == key:
                b.configure(fg=FG)
            else:
                b.configure(fg=DIM)

    def _refresh_service_pill(self, text, color=None):
        self.lbl_service.configure(text=text)
        self.svc_dot.delete("all")
        if color:
            self.svc_dot.create_oval(1, 1, 9, 9, fill=color, outline="")
        else:
            self.svc_dot.create_oval(1, 1, 9, 9, fill=DIM, outline="")

    # -- fans tab --
    def _build_fans_tab(self):
        for child in list(self.tab_fans.winfo_children()):
            child.destroy()
        if not self.chans:
            tk.Label(self.tab_fans, text="No controllable fan channels found.",
                     bg=BG, fg=DIM, font=("Sans", 10)).pack(pady=24)
            return
        for i, cid in enumerate(self.chans):
            self._build_channel_card(i, cid)

    def _build_channel_card(self, index, cid):
        ch = self.chans[cid]
        ccfg = self.cfg["channels"].setdefault(cid, json.loads(json.dumps(
            DEFAULT_CHANNELS.get(cid, {"label": cid, "mode": "auto",
                                       "manual_percent": 50.0, "min_percent": 25.0,
                                       "curve": dict(DEFAULT_CURVE)}))))
        label = ccfg.get("label", cid)
        color = CHANNEL_COLORS[index % len(CHANNEL_COLORS)]

        card = tk.Frame(self.tab_fans, bg=CARD, highlightthickness=1,
                        highlightbackground=LINE)
        card.pack(fill="x", pady=(0, 8))
        tk.Frame(card, bg=color, width=4).pack(side="left", fill="y")
        inner = tk.Frame(card, bg=CARD)
        inner.pack(side="left", fill="both", expand=True, padx=12, pady=8)

        # title + live RPM/duty on one row
        head = tk.Frame(inner, bg=CARD)
        head.pack(fill="x")
        tk.Label(head, text=label, bg=CARD, fg=FG,
                 font=("Sans", 11, "bold")).pack(side="left")
        right = tk.Frame(head, bg=CARD)
        right.pack(side="right")
        duty = tk.Label(right, text="", bg=CARD, fg=DIM, font=("Sans", 9))
        duty.pack(side="right", padx=(8, 0))
        rpm = tk.Label(right, text="— RPM", bg=CARD, fg=FG,
                       font=("Sans", 12, "bold"))
        rpm.pack(side="right")

        # mode selector + live hint on one row
        segrow = tk.Frame(inner, bg=CARD)
        segrow.pack(fill="x", pady=(6, 0))
        mode_var = tk.StringVar(value=ccfg.get("mode", "auto"))
        seg = Segmented(segrow, [("auto", "Auto"), ("curve", "Curve"),
                                 ("manual", "Manual")], mode_var,
                        command=lambda c=cid: self._mode_changed(c))
        seg.pack(side="left")
        live = tk.Label(segrow, text="", bg=CARD, fg=DIM, font=("Sans", 9))
        live.pack(side="right", pady=(3, 0))

        # controls container (empty in Auto mode)
        ctrl = tk.Frame(inner, bg=CARD)
        ctrl.pack(fill="x")

        # curve controls
        cv = ccfg.get("curve", dict(DEFAULT_CURVE))
        curve_frame = tk.Frame(ctrl, bg=CARD)
        curve_frame.columnconfigure(0, weight=1, uniform="c")
        curve_frame.columnconfigure(1, weight=1, uniform="c")

        disp_map = getattr(self, "_temp_disp_to_id", {})
        temp_disps = []
        for t in sorted(self.temps):
            d = self._temp_display(t)
            disp_map[d] = t
            temp_disps.append(d)
        cur_tid = cv.get("temp", "k10temp:temp1")
        cur_disp = self._temp_display(cur_tid)
        if cur_disp not in temp_disps:
            temp_disps.append(cur_disp)
        disp_map[cur_disp] = cur_tid
        self._temp_disp_to_id = disp_map

        trow = tk.Frame(curve_frame, bg=CARD)
        trow.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(8, 4))
        trow.columnconfigure(1, weight=1)
        tk.Label(trow, text="Temp source", bg=CARD, fg=DIM,
                 font=("Sans", 9)).grid(row=0, column=0, sticky="w")
        temp_disp_var = tk.StringVar(value=cur_disp)
        temp_combo = ttk.Combobox(trow, textvariable=temp_disp_var,
                                  values=temp_disps, state="readonly",
                                  style="Dark.TCombobox", width=24,
                                  font=("Sans", 9))
        temp_combo.grid(row=0, column=1, sticky="ew", padx=(10, 0))

        temp_id = [cur_tid]
        curve_vars = {
            "min_temp": tk.DoubleVar(value=float(cv.get("min_temp", 45))),
            "max_temp": tk.DoubleVar(value=float(cv.get("max_temp", 80))),
            "min_percent": tk.DoubleVar(value=float(cv.get("min_percent", 30))),
            "max_percent": tk.DoubleVar(value=float(cv.get("max_percent", 100))),
        }
        sl_specs = [
            ("min_temp", "Start temp", 20, 90, 1, "°C"),
            ("max_temp", "Full temp", 30, 100, 1, "°C"),
            ("min_percent", "Min speed", SAFETY_MIN, 100, 1, "%"),
            ("max_percent", "Max speed", SAFETY_MIN, 100, 1, "%"),
        ]
        curve_sliders = []
        for j, (key, txt, lo, hi, st, unit) in enumerate(sl_specs):
            sl = Slider(curve_frame, txt, curve_vars[key], lo, hi, st, unit,
                        accent=color, on_change=self._schedule_save)
            sl.grid(row=1 + j // 2, column=j % 2, sticky="ew",
                    padx=(0, 10) if j % 2 == 0 else (10, 0),
                    pady=(0, 6))
            curve_sliders.append(sl)

        # manual controls
        manual_frame = tk.Frame(ctrl, bg=CARD)
        manual_frame.columnconfigure(0, weight=1, uniform="m")
        manual_frame.columnconfigure(1, weight=1, uniform="m")
        manual_var = tk.DoubleVar(value=float(ccfg.get("manual_percent", 50)))
        floor_var = tk.DoubleVar(value=float(ccfg.get("min_percent", 25)))
        Slider(manual_frame, "Manual speed", manual_var, SAFETY_MIN, 100, 1, "%",
               accent=color, on_change=self._schedule_save).grid(
            row=0, column=0, sticky="ew", padx=(0, 10), pady=(10, 2))
        Slider(manual_frame, "Safety floor", floor_var, SAFETY_MIN, 100, 1, "%",
               accent=color, on_change=self._schedule_save).grid(
            row=0, column=1, sticky="ew", padx=(10, 0), pady=(10, 2))

        self.chan_state[cid] = {
            "mode_var": mode_var, "seg": seg,
            "manual_var": manual_var, "floor_var": floor_var,
            "curve_vars": curve_vars, "curve_frame": curve_frame,
            "manual_frame": manual_frame, "curve_sliders": curve_sliders,
            "temp_disp": temp_disp_var, "temp_id": temp_id,
            "temp_combo": temp_combo,
            "live": live, "rpm": rpm, "duty": duty,
        }

        def on_temp(_e, c=cid):
            s = self.chan_state[c]
            s["temp_id"][0] = self._temp_disp_to_id.get(
                s["temp_disp"].get(), s["temp_id"][0])
            self._schedule_save()

        temp_combo.bind("<<ComboboxSelected>>", on_temp)
        self._mode_changed(cid, save=False)

    def _temp_display(self, tid):
        t = self.temps.get(tid)
        if t:
            return f"{t['label']} — {t['name']}"
        return f"{tid} (unavailable)"

    def _mode_changed(self, cid, save=True):
        cs = self.chan_state[cid]
        mode = cs["mode_var"].get()
        cs["curve_frame"].pack_forget()
        cs["manual_frame"].pack_forget()
        if mode == "curve":
            cs["curve_frame"].pack(fill="x")
        elif mode == "manual":
            cs["manual_frame"].pack(fill="x")
        if save:
            self._schedule_save()

    # -- rgb tab --
    def _build_rgb_tab(self):
        for child in list(self.tab_rgb.winfo_children()):
            child.destroy()
        rgb = self.cfg["rgb"]

        # status card
        card = tk.Frame(self.tab_rgb, bg=CARD, highlightthickness=1,
                        highlightbackground=LINE)
        card.pack(fill="x", pady=(0, 8))
        sw = tk.Canvas(card, width=42, height=42, bg=CARD,
                       highlightthickness=0, bd=0)
        sw.pack(side="left", padx=(12, 10), pady=8)
        self.sw_status = sw
        mid = tk.Frame(card, bg=CARD)
        mid.pack(side="left", pady=8)
        self.lbl_color = tk.Label(mid, text="#------", bg=CARD, fg=FG,
                                  font=("Sans", 12, "bold"))
        self.lbl_color.pack(anchor="w")
        self.lbl_rpm = tk.Label(mid, text="— RPM", bg=CARD, fg=DIM,
                                font=("Sans", 9))
        self.lbl_rpm.pack(anchor="w")
        self.lbl_pct = tk.Label(card, text="—%", bg=CARD, fg=FG,
                                font=("Sans", 20, "bold"))
        self.lbl_pct.pack(side="right", padx=14)

        # settings card: toggles + colours
        tcard = tk.Frame(self.tab_rgb, bg=CARD, highlightthickness=1,
                         highlightbackground=LINE)
        tcard.pack(fill="x", pady=(0, 8))
        self.var_rgb_enabled = tk.BooleanVar(value=bool(rgb.get("enabled", True)))
        self.var_rgb_override = tk.BooleanVar(value=bool(rgb.get("override", False)))
        Toggle(tcard, "Sync RGB brightness to fan RPM", self.var_rgb_enabled,
               command=self._on_sync_toggle).pack(fill="x", padx=12, pady=(10, 5))
        Toggle(tcard, "Override — fixed colour", self.var_rgb_override,
               command=self._schedule_save).pack(fill="x", padx=12, pady=(0, 8))
        tk.Frame(tcard, bg=LINE, height=1).pack(fill="x", padx=12, pady=(0, 2))
        self.sw_base = self._color_row(tcard, "Base colour",
                                       rgb.get("base_color", "#FF6600"),
                                       self._pick_base, top_pad=6)
        self.sw_over = self._color_row(tcard, "Override colour",
                                       rgb.get("override_color", "#FFFFFF"),
                                       self._pick_override, top_pad=4)

        # brightness card: curve/fixed + source + updates
        cur = tk.Frame(self.tab_rgb, bg=CARD, highlightthickness=1,
                       highlightbackground=LINE)
        cur.pack(fill="x")
        cur.columnconfigure(0, weight=1, uniform="r")
        cur.columnconfigure(1, weight=1, uniform="r")
        self.curve_frame = cur
        v1 = tk.DoubleVar(value=float(rgb.get("min_percent", 10)))
        v2 = tk.DoubleVar(value=float(rgb.get("max_percent", 100)))
        v3 = tk.DoubleVar(value=float(rgb.get("min_rpm", 0)))
        v4 = tk.DoubleVar(value=float(rgb.get("max_rpm", 3300)))
        self.vars.update({"rgb_min_percent": v1, "rgb_max_percent": v2,
                          "rgb_min_rpm": v3, "rgb_max_rpm": v4})
        self.sync_widgets = []
        for txt, var, lo, hi, unit, row_, col_, pad, pady in (
            ("Idle brightness", v1, 0, 100, "%", 0, 0, (12, 10), (10, 5)),
            ("Max brightness", v2, 0, 100, "%", 0, 1, (10, 12), (10, 5)),
            ("Idle RPM", v3, 0, 6000, "", 1, 0, (12, 10), (0, 5)),
            ("Max RPM", v4, 500, 6000, "", 1, 1, (10, 12), (0, 5)),
        ):
            sl = Slider(cur, txt, var, lo, hi, 1, unit, accent=ACCENT,
                        on_change=self._schedule_save)
            sl.grid(row=row_, column=col_, sticky="ew", padx=pad, pady=pady)
            self.sync_widgets.append(sl)

        # fixed brightness (used when sync is off)
        vf = tk.DoubleVar(value=float(rgb.get("fixed_percent", 100.0)))
        self.vars["rgb_fixed_percent"] = vf
        self.fixed_slider = Slider(cur, "Fixed brightness", vf, 0, 100, 1, "%",
                                   accent=ACCENT, on_change=self._schedule_save)
        self.fixed_slider.grid(row=2, column=0, columnspan=2, sticky="ew",
                               padx=(12, 12), pady=(8, 4))

        # RPM source
        srcrow = tk.Frame(cur, bg=CARD)
        srcrow.grid(row=3, column=0, columnspan=2, sticky="ew", padx=12,
                    pady=(4, 4))
        self.srcrow = srcrow
        srcrow.columnconfigure(1, weight=1)
        tk.Label(srcrow, text="RPM source", bg=CARD, fg=DIM,
                 font=("Sans", 9)).grid(row=0, column=0, sticky="w")

        self._disp_to_chan = {}
        self._chan_to_disp = {}
        src_disps = []
        for cid in self.chans:
            ccfg = self.cfg["channels"].get(cid, {})
            d = ccfg.get("label", cid)
            self._disp_to_chan[d] = cid
            self._chan_to_disp[cid] = d
            src_disps.append(d)
        cur_src = rgb.get("rpm_source", "amdgpu:pwm1")
        if cur_src not in self._chan_to_disp and src_disps:
            cur_src = list(self.chans)[0]
        cur_disp = self._chan_to_disp.get(cur_src, cur_src)
        if cur_disp not in src_disps:
            src_disps.append(cur_disp)
            self._disp_to_chan[cur_disp] = cur_src
        src_var = tk.StringVar(value=cur_disp)
        self.vars["rpm_source_disp"] = src_var
        combo = ttk.Combobox(srcrow, textvariable=src_var, values=src_disps,
                             state="readonly", style="Dark.TCombobox",
                             width=18, font=("Sans", 9))
        combo.grid(row=0, column=1, sticky="ew", padx=(10, 0))
        combo.bind("<<ComboboxSelected>>", self._schedule_save)

        # divider + update settings at the bottom
        tk.Frame(cur, bg=LINE, height=1).grid(row=4, column=0, columnspan=2,
                                              sticky="ew", padx=12, pady=(2, 2))
        vp = tk.DoubleVar(value=float(self.cfg.get("poll_interval", 2.0)))
        vc = tk.DoubleVar(value=float(rgb.get("min_change", 4)))
        self.vars.update({"poll_interval": vp, "rgb_min_change": vc})
        Slider(cur, "Sample period", vp, 0.5, 10.0, 0.5, "s", accent=ACCENT,
               on_change=self._schedule_save).grid(
            row=5, column=0, sticky="ew", padx=(12, 10), pady=(4, 10))
        Slider(cur, "Brightness step", vc, 0, 20, 1, "%", accent=ACCENT,
               on_change=self._schedule_save).grid(
            row=5, column=1, sticky="ew", padx=(10, 12), pady=(4, 10))
        self._apply_sync_visibility(save=False)

    def _on_sync_toggle(self):
        self._apply_sync_visibility(save=True)

    def _apply_sync_visibility(self, save=True):
        """Show RPM-curve controls when synced, Fixed brightness when not."""
        synced = bool(self.var_rgb_enabled.get())
        for w in self.sync_widgets:
            if synced:
                w.grid()
            else:
                w.grid_remove()
        if synced:
            self.fixed_slider.grid_remove()
            self.srcrow.grid()
        else:
            self.fixed_slider.grid()
            self.srcrow.grid_remove()
        if save:
            self._schedule_save()

    def _color_row(self, parent, text, color, command, top_pad=12):
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x", padx=12, pady=(top_pad, 8))
        tk.Label(row, text=text, bg=CARD, fg=DIM,
                 font=("Sans", 9)).pack(side="left")
        flat_button(row, "Pick…", command).pack(side="right")
        sw = tk.Canvas(row, width=22, height=22, bg=CARD,
                       highlightthickness=1, highlightbackground=LINE, bd=0)
        sw.pack(side="right", padx=8)
        self._paint_swatch(sw, color)
        return sw

    @staticmethod
    def _paint_swatch(canvas, color):
        w = int(canvas["width"])
        h = int(canvas["height"])
        canvas.delete("all")
        canvas.create_rectangle(1, 1, w - 1, h - 1, fill=color, outline="")

    @staticmethod
    def _paint_status_swatch(canvas, color):
        canvas.delete("all")
        canvas.create_oval(2, 2, 44, 44, fill=color, outline="#2a2f3d", width=2)

    # -- events --
    def _pick_base(self):
        _, hexc = colorchooser.askcolor(
            initialcolor=self.cfg["rgb"].get("base_color", "#FF6600"),
            title="Base colour (max speed)", parent=self)
        if hexc:
            self.cfg["rgb"]["base_color"] = hexc.upper()
            self._paint_swatch(self.sw_base, self.cfg["rgb"]["base_color"])
            self._apply()

    def _pick_override(self):
        _, hexc = colorchooser.askcolor(
            initialcolor=self.cfg["rgb"].get("override_color", "#FFFFFF"),
            title="Override colour", parent=self)
        if hexc:
            self.cfg["rgb"]["override_color"] = hexc.upper()
            self._paint_swatch(self.sw_over, self.cfg["rgb"]["override_color"])
            self._apply()

    def _reload(self):
        self.chans, self.temps = discover()
        self.cfg = self.load_config()
        self.chan_state = {}
        self._build_fans_tab()
        self._build_rgb_tab()
        self._last_mtime = self.config_mtime()

    def _reset(self):
        self.cfg = json.loads(json.dumps(DEFAULTS))
        self._reload()

    # -- live loop --
    def _compute_preview(self, cid, temps):
        cs = self.chan_state[cid]
        mode = cs["mode_var"].get()
        if mode == "auto":
            return None, None
        floor = max(SAFETY_MIN, float(cs["floor_var"].get() or SAFETY_MIN))
        if mode == "manual":
            return max(floor, min(100.0, float(cs["manual_var"].get()))), None
        tid = cs["temp_id"][0]
        t = temps.get(tid)
        if t is None:
            return None, None
        lo = float(cs["curve_vars"]["min_temp"].get())
        hi = float(cs["curve_vars"]["max_temp"].get())
        if hi <= lo:
            hi = lo + 1
        ratio = max(0.0, min(1.0, (t["value"] - lo) / (hi - lo)))
        mn = float(cs["curve_vars"]["min_percent"].get())
        mx = float(cs["curve_vars"]["max_percent"].get())
        pct = max(floor, min(100.0, mn + (mx - mn) * ratio))
        return pct, t["value"]

    def _tick(self):
        self.chans, self.temps = discover()
        cpu_t, gpu_t = cpu_gpu_temp_text(self.temps)
        self.lbl_cpu_temp.configure(text=cpu_t)
        self.lbl_gpu_temp.configure(text=gpu_t)
        stat = read_cpu_stat()
        cpu_use = cpu_usage_percent(getattr(self, "_cpu_prev", None), stat)
        self._cpu_prev = stat
        gpu_use = read_gpu_busy()
        self.lbl_cpu_use.configure(text=f"{cpu_use:.0f}%" if cpu_use is not None else "")
        self.lbl_gpu_use.configure(text=f"{gpu_use}%" if gpu_use is not None else "")

        for cid, cs in self.chan_state.items():
            ch = self.chans.get(cid)
            rpm, pwm_pct = None, None
            if ch:
                rpm = ch["rpm"]
                en = read_int(ch["enable_path"])
                pwm = read_int(ch["pwm_path"])
                if pwm is not None:
                    pwm_pct = (pwm / ch["pwm_max"] * 100.0) if en == 1 else None
            pct, temp_v = self._compute_preview(cid, self.temps)
            mode = cs["mode_var"].get()
            if mode == "auto":
                live_txt = "BIOS auto"
            elif pct is not None:
                live_txt = (f"{temp_v:.0f}°C  →  {pct:.0f}%"
                            if temp_v is not None else f"→ {pct:.0f}%")
            else:
                live_txt = ""
            cs["live"].configure(text=live_txt)
            cs["rpm"].configure(text=f"{rpm} RPM" if rpm is not None else "— RPM")
            cs["duty"].configure(text=f"{pwm_pct:.0f}%" if pwm_pct is not None else "")

        # RGB status
        rgb = self.cfg["rgb"]
        src = self._disp_to_chan.get(self.vars.get("rpm_source_disp").get() if
                                     "rpm_source_disp" in self.vars else None,
                                     rgb.get("rpm_source"))
        ch = self.chans.get(src)
        rpm = ch["rpm"] if ch else None
        preview = dict(rgb)
        try:
            preview["enabled"] = bool(self.var_rgb_enabled.get())
            preview["override"] = bool(self.var_rgb_override.get())
            for k, vk in (("min_percent", "rgb_min_percent"),
                          ("max_percent", "rgb_max_percent"),
                          ("min_rpm", "rgb_min_rpm"),
                          ("max_rpm", "rgb_max_rpm"),
                          ("fixed_percent", "rgb_fixed_percent")):
                preview[k] = float(self.vars[vk].get())
        except (KeyError, ValueError, tk.TclError):
            pass
        pct, color = compute_rgb_target(preview, rpm)
        self.lbl_rpm.configure(text=f"{rpm if rpm is not None else '—'} RPM")
        self.lbl_pct.configure(text=f"{pct:.0f}%")
        self.lbl_color.configure(text=color)
        self._paint_status_swatch(self.sw_status, color)

        # service pill every ~3 s
        now = time.monotonic()
        if now - self._last_svc_poll > 3.0:
            self._last_svc_poll = now
            try:
                self._svc_state = subprocess.run(
                    ["systemctl", "is-active", SERVICE],
                    capture_output=True, text=True, timeout=2).stdout.strip()
            except Exception:
                self._svc_state = "unknown"
        st = self._svc_state
        if st == "active":
            self._refresh_service_pill("active", GOOD)
        else:
            self._refresh_service_pill(st, "#f87171")

        # external config edits
        mt = self.config_mtime()
        if mt != self._last_mtime and self._save_job is None:
            self._last_mtime = mt
            self.chans, self.temps = discover()
            self.cfg = self.load_config()
            self.chan_state = {}
            self._build_fans_tab()
            self._build_rgb_tab()
            self._last_mtime = mt
        else:
            self._last_mtime = mt

        self.after(500, self._tick)


def main():
    app = FanHubGui()
    app.mainloop()


if __name__ == "__main__":
    main()
