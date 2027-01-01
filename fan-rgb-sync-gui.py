#!/usr/bin/env python3
"""
fan-rgb-sync-gui.py — control panel for fan-rgb-sync.

Writes the same JSON config the daemon hot-reloads, so changes apply live
without root. Shows live fan RPM and the resulting brightness/colour.
"""

import glob
import json
import os
import subprocess
import sys
import time
import tkinter as tk
from tkinter import colorchooser, messagebox, ttk

CONFIG_FILE = os.environ.get(
    "FAN_RGB_CONFIG",
    os.path.join(os.path.expanduser("~"), ".config", "fan-rgb-sync", "config.json"),
)

DEFAULTS = {
    "enabled": True,
    "base_color": "#FF6600",
    "min_percent": 10,
    "max_percent": 100,
    "min_rpm": 0,
    "max_rpm": 3300,
    "override": False,
    "override_color": "#FFFFFF",
    "mode": "Static",
    "update_period": 2.0,
    "min_change": 4,
}


# ---------------- helpers ----------------
def find_amdgpu_hwmon():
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

def hex_to_rgb(color):
    s = str(color).strip().lstrip("#")
    if len(s) != 6:
        raise ValueError(color)
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))

def rgb_to_hex(rgb):
    return "#%02X%02X%02X" % tuple(max(0, min(255, int(round(v)))) for v in rgb)

def parse_hex_safe(color, fallback="#FFFFFF"):
    try:
        return hex_to_rgb(color)
    except (ValueError, TypeError):
        return hex_to_rgb(fallback)

def compute_target(cfg, rpm):
    """Mirror of the daemon's mapping, for live preview."""
    if cfg.get("override"):
        return 100.0, cfg.get("override_color", "#FFFFFF")
    min_p, max_p = float(cfg["min_percent"]), float(cfg["max_percent"])
    lo, hi = float(cfg["min_rpm"]), float(cfg["max_rpm"])
    if hi <= lo:
        hi = lo + 1
    ratio = 0.0 if rpm is None else max(0.0, min(1.0, (rpm - lo) / (hi - lo)))
    pct = min_p + (max_p - min_p) * ratio
    r, g, b = parse_hex_safe(cfg.get("base_color", "#FF6600"))
    s = max(0.0, min(100.0, pct)) / 100.0
    return pct, rgb_to_hex((r * s, g * s, b * s))


# ---------------- app ----------------
class FanRgbGui(tk.Tk):
    def __init__(self):
        super().__init__(className="fan-rgb-sync-gui")
        self.title("Nitro RGB Fan Sync")
        self.resizable(False, False)
        self.configure(bg="#16181d")
        self._set_window_icon()

        self.hwmon = find_amdgpu_hwmon()
        self.fan_path = os.path.join(self.hwmon, "fan1_input") if self.hwmon else None
        self.cfg = self.load_config()

        self.style = ttk.Style(self)
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass
        self._setup_style()

        self.vars = {}
        self._build_ui()
        self._load_into_widgets()
        self._save_job = None
        self._tick()

    def _set_window_icon(self):
        """Use the installed fan icon as the window/taskbar icon."""
        script_dir = os.path.dirname(os.path.realpath(__file__))
        candidates = [
            "/usr/share/icons/hicolor/256x256/apps/fan-rgb-sync.png",
            os.path.join(script_dir, "icons", "fan-rgb-sync.png"),
            os.path.join(script_dir, "fan-rgb-sync.png"),
        ]
        for path in candidates:
            if os.path.exists(path):
                try:
                    self._icon_img = tk.PhotoImage(file=path)
                    self.iconphoto(True, self._icon_img)
                    return
                except tk.TclError:
                    continue

    # -- style --
    def _setup_style(self):
        bg = "#16181d"
        fg = "#e6e6e6"
        self.style.configure(".", background=bg, foreground=fg,
                             fieldbackground="#252831", bordercolor="#333844")
        self.style.configure("TFrame", background=bg)
        self.style.configure("TLabel", background=bg, foreground=fg)
        self.style.configure("Dim.TLabel", background=bg, foreground="#8a93a6")
        self.style.configure("Big.TLabel", background=bg, foreground="#ffffff",
                             font=("Sans", 15, "bold"))
        self.style.configure("TCheckbutton", background=bg, foreground=fg)
        self.style.map("TCheckbutton", background=[("active", bg)])
        self.style.configure("Horizontal.TScale", background=bg,
                             troughcolor="#252831")
        self.style.configure("TButton", background="#252831", foreground=fg,
                             borderwidth=0, padding=6)
        self.style.map("TButton", background=[("active", "#333844")])

    # -- config I/O --
    def load_config(self):
        cfg = dict(DEFAULTS)
        try:
            with open(CONFIG_FILE) as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
        except (OSError, ValueError):
            pass
        return cfg

    def save_config(self, *_, silent=False):
        """Atomic write; daemon hot-reloads on mtime change."""
        self.cfg = {k: v for k, v in self.cfg.items() if k in DEFAULTS}
        try:
            os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.cfg, f, indent=2)
            os.replace(tmp, CONFIG_FILE)
        except OSError as e:
            if not silent:
                messagebox.showerror("Save failed", f"Could not write {CONFIG_FILE}:\n{e}")

    def config_mtime(self):
        try:
            return os.stat(CONFIG_FILE).st_mtime
        except OSError:
            return None

    # -- geometry --
    def _swatch(self, parent, size=34):
        c = tk.Canvas(parent, width=size, height=size, highlightthickness=1,
                      highlightbackground="#333844", bg="#16181d")
        return c

    @staticmethod
    def _paint_swatch(canvas, color):
        canvas.delete("all")
        canvas.create_rectangle(0, 0, int(canvas["width"]), int(canvas["height"]),
                                fill=color, outline="")

    # -- UI --
    def _build_ui(self):
        pad = {"padx": 14}
        outer = ttk.Frame(self, padding=14)
        outer.grid(row=0, column=0, sticky="nsew")

        # Status card
        status = tk.Frame(outer, bg="#1e2129", highlightthickness=1,
                          highlightbackground="#2a2e39")
        status.grid(row=0, column=0, sticky="ew", pady=(0, 12))

        self.lbl_rpm = ttk.Label(status, text="— RPM", style="Big.TLabel")
        self.lbl_rpm.grid(row=0, column=0, sticky="w", padx=12, pady=(10, 0))
        self.lbl_pct = ttk.Label(status, text="—%", style="Big.TLabel")
        self.lbl_pct.grid(row=0, column=1, sticky="w", padx=12, pady=(10, 0))

        self.sw_status = self._swatch(status, 34)
        self.sw_status.grid(row=0, column=2, sticky="e", padx=12, pady=(10, 0))
        self.lbl_color = ttk.Label(status, text="#------", style="Dim.TLabel")
        self.lbl_color.grid(row=1, column=2, sticky="e", padx=12, pady=(0, 10))

        self.lbl_service = ttk.Label(status, text="service: …", style="Dim.TLabel")
        self.lbl_service.grid(row=1, column=0, columnspan=2, sticky="w",
                              padx=12, pady=(0, 10))
        status.columnconfigure(1, weight=1)

        # Enable / override row
        row = 0
        toggles = ttk.Frame(outer)
        toggles.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self.var_enabled = tk.BooleanVar()
        ttk.Checkbutton(toggles, text="Sync brightness to fan RPM",
                        variable=self.var_enabled,
                        command=self._on_change).grid(row=0, column=0, sticky="w")
        self.var_override = tk.BooleanVar()
        ttk.Checkbutton(toggles, text="Override (fixed colour)",
                        variable=self.var_override,
                        command=self._on_change).grid(row=1, column=0, sticky="w", pady=(4, 0))

        # Colours
        cols = ttk.LabelFrame(outer, text="Colours", padding=10)
        cols.grid(row=2, column=0, sticky="ew", pady=(0, 8))

        ttk.Label(cols, text="Base colour (max speed)").grid(row=0, column=0, sticky="w")
        self.sw_base = self._swatch(cols)
        self.sw_base.grid(row=0, column=1, padx=8)
        ttk.Button(cols, text="Pick…", command=self._pick_base).grid(row=0, column=2)

        ttk.Label(cols, text="Override colour").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.sw_over = self._swatch(cols)
        self.sw_over.grid(row=1, column=1, padx=8, pady=(8, 0))
        ttk.Button(cols, text="Pick…", command=self._pick_override).grid(row=1, column=2, pady=(8, 0))

        # Sliders
        sliders = ttk.LabelFrame(outer, text="Curve", padding=10)
        sliders.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        sliders.columnconfigure(1, weight=1)

        self._scale(sliders, 0, "Idle brightness", "min_percent", 0, 100, "%")
        self._scale(sliders, 1, "Max brightness", "max_percent", 0, 100, "%")
        self._scale(sliders, 2, "Idle RPM", "min_rpm", 0, 6000, "")
        self._scale(sliders, 3, "Max RPM", "max_rpm", 500, 6000, "")

        # Misc
        misc = ttk.LabelFrame(outer, text="Updates", padding=10)
        misc.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        misc.columnconfigure(1, weight=1)
        self._scale(misc, 0, "Sample period", "update_period", 0.5, 5.0, "s", step=0.5)
        self._scale(misc, 1, "Min change", "min_change", 0, 20, "%", step=1)

        # Buttons
        btns = ttk.Frame(outer)
        btns.grid(row=5, column=0, sticky="ew")
        ttk.Button(btns, text="Reload from disk", command=self._reload).pack(side="left")
        ttk.Button(btns, text="Defaults", command=self._reset).pack(side="left", padx=6)
        ttk.Button(btns, text="Quit", command=self.destroy).pack(side="right")

    def _scale(self, parent, row, label, key, lo, hi, unit, step=None):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3)
        var = tk.DoubleVar() if isinstance(lo, float) or isinstance(hi, float) else tk.IntVar()
        self.vars[key] = var

        def fmt(v):
            if step or unit == "s":
                return f"{float(v):.1f}{unit}"
            return f"{int(float(v))}{unit}"

        val_lbl = ttk.Label(parent, text="", width=7, style="Dim.TLabel")
        val_lbl.grid(row=row, column=2, sticky="e")
        self.vars[f"_{key}_label"] = val_lbl

        sc = ttk.Scale(parent, from_=lo, to=hi, variable=var,
                       state="normal")
        sc.grid(row=row, column=1, sticky="ew", padx=8)
        if step:
            # snap to step on release
            def on_rel(_e, s=sc, v=var, st=step):
                try:
                    nv = round(float(v.get()) / st) * st
                    v.set(nv)
                except (ValueError, tk.TclError):
                    pass
                self._on_change()
            sc.bind("<ButtonRelease-1>", on_rel)
        val_lbl.configure(text=fmt(lo))
        sc.configure(command=lambda v, l=val_lbl, f=fmt: l.configure(text=f(v)))
        # keep callback after widget creation
        sc.configure(command=lambda v, l=val_lbl, f=fmt, k=key: (
            l.configure(text=f(v)), self._var_updated(k)
        ))

    def _load_into_widgets(self):
        c = self.cfg
        self.var_enabled.set(bool(c["enabled"]))
        self.var_override.set(bool(c["override"]))
        for key, var in self.vars.items():
            if key.startswith("_"):
                continue
            try:
                var.set(c.get(key, DEFAULTS.get(key)))
            except (ValueError, tk.TclError):
                pass
        # refresh labels
        for key in ("min_percent", "max_percent", "min_rpm", "max_rpm",
                    "update_period", "min_change"):
            v = self.vars[key].get()
            unit = "%" if key in ("min_percent", "max_percent", "min_change") \
                else ("s" if key == "update_period" else "")
            txt = f"{float(v):.1f}{unit}" if unit == "s" else f"{int(round(float(v)))}{unit}"
            self.vars[f"_{key}_label"].configure(text=txt)
        self._paint_swatch(self.sw_base, c["base_color"])
        self._paint_swatch(self.sw_over, c["override_color"])

    # -- events --
    def _var_updated(self, key):
        self._on_change()

    def _on_change(self, *_):
        # debounce writes while dragging
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except Exception:
                pass
        self._save_job = self.after(250, self._apply)

    def _apply(self, *_):
        self._save_job = None
        self.cfg["enabled"] = bool(self.var_enabled.get())
        self.cfg["override"] = bool(self.var_override.get())
        for key in ("min_percent", "max_percent", "min_rpm", "max_rpm",
                    "update_period", "min_change"):
            try:
                v = float(self.vars[key].get())
            except (ValueError, tk.TclError):
                v = DEFAULTS[key]
            if key in ("min_percent", "max_percent", "min_change"):
                v = int(round(v))
            elif key in ("min_rpm", "max_rpm"):
                v = int(round(v))
            self.cfg[key] = v
        self.save_config()

    def _pick_base(self):
        rgb, hexc = colorchooser.askcolor(
            initialcolor=self.cfg.get("base_color", "#FF6600"),
            title="Base colour (max speed)", parent=self)
        if hexc:
            self.cfg["base_color"] = hexc.upper()
            self._paint_swatch(self.sw_base, self.cfg["base_color"])
            self._apply()

    def _pick_override(self):
        rgb, hexc = colorchooser.askcolor(
            initialcolor=self.cfg.get("override_color", "#FFFFFF"),
            title="Override colour", parent=self)
        if hexc:
            self.cfg["override_color"] = hexc.upper()
            self._paint_swatch(self.sw_over, self.cfg["override_color"])
            self._apply()

    def _reload(self):
        self.cfg = self.load_config()
        self._load_into_widgets()

    def _reset(self):
        self.cfg = dict(DEFAULTS)
        self._load_into_widgets()
        self._apply()

    # -- live loop --
    def _tick(self):
        rpm = read_int(self.fan_path) if self.fan_path else None
        cfg = dict(self.cfg)
        # reflect current widgets even before debounce fires
        try:
            cfg["enabled"] = bool(self.var_enabled.get())
            cfg["override"] = bool(self.var_override.get())
            for k in ("min_percent", "max_percent", "min_rpm", "max_rpm"):
                cfg[k] = float(self.vars[k].get())
            cfg["base_color"] = self.cfg.get("base_color", "#FF6600")
            cfg["override_color"] = self.cfg.get("override_color", "#FFFFFF")
        except (ValueError, tk.TclError):
            pass

        pct, color = compute_target(cfg, rpm)
        self.lbl_rpm.configure(text=f"{rpm if rpm is not None else '—'} RPM")
        self.lbl_pct.configure(text=f"{pct:.0f}%")
        self.lbl_color.configure(text=color)
        self._paint_swatch(self.sw_status, color)

        # service state: poll every ~3 s instead of every tick
        now = time.monotonic()
        if now - getattr(self, "_last_svc_poll", 0) > 3.0:
            self._last_svc_poll = now
            try:
                self._svc_state = subprocess.run(
                    ["systemctl", "is-active", "fan-rgb-sync"],
                    capture_output=True, text=True, timeout=2).stdout.strip()
            except Exception:
                self._svc_state = "unknown"
        st = getattr(self, "_svc_state", "unknown")
        if st == "active":
            self.lbl_service.configure(text="service: active" + ("" if cfg["enabled"] else " (paused)"),
                                       foreground="#7ddc8f")
        else:
            self.lbl_service.configure(text=f"service: {st}", foreground="#ff8080")

        # pick up external config edits
        mt = self.config_mtime()
        if mt != getattr(self, "_last_mtime", None):
            self._last_mtime = mt
            self.cfg = self.load_config()

        self.after(500, self._tick)


def main():
    app = FanRgbGui()
    app.mainloop()


if __name__ == "__main__":
    main()
