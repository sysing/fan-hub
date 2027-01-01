#!/usr/bin/env python3
"""
fan-hub-gui.py — control panel for fan-hub.

Tabs:
  * Fans — per-channel (CPU/case/GPU) live RPM, PWM %, temperature, mode
           (auto / curve / manual) and curve/manual controls
  * RGB  — fan-linked RGB brightness for Sapphire Nitro+ cards

Writes the JSON config the daemon hot-reloads, so changes apply live
without root.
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

def discover():
    chans, temps = {}, {}
    for h in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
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

# ---------------- app ----------------
class FanHubGui(tk.Tk):
    BG = "#16181d"
    CARD = "#1e2129"
    LINE = "#2a2e39"
    FG = "#e6e6e6"
    DIM = "#8a93a6"
    ACCENT = "#4da6ff"

    def __init__(self):
        super().__init__(className="fan-hub-gui")
        self.title("Fan Hub")
        self.configure(bg=self.BG)
        self._set_window_icon()

        self.style = ttk.Style(self)
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass
        self._setup_style()

        self._save_job = None
        self._last_svc_poll = 0.0
        self._svc_state = "?"
        self._last_mtime = None
        self.chan_state = {}
        self.vars = {}

        self.chans, self.temps = discover()
        self.cfg = self.load_config()
        self._last_mtime = self.config_mtime()

        self._build_ui()
        self._tick()

    # -- theme --
    def _setup_style(self):
        s = self.style
        s.configure(".", background=self.BG, foreground=self.FG,
                    fieldbackground="#252831", bordercolor="#333844")
        s.configure("TFrame", background=self.BG)
        s.configure("Card.TFrame", background=self.CARD)
        s.configure("TLabel", background=self.BG, foreground=self.FG)
        s.configure("Card.TLabel", background=self.CARD, foreground=self.FG)
        s.configure("Dim.TLabel", background=self.BG, foreground=self.DIM)
        s.configure("CardDim.TLabel", background=self.CARD, foreground=self.DIM)
        s.configure("Title.TLabel", background=self.CARD, foreground="#ffffff",
                    font=("Sans", 11, "bold"))
        s.configure("Big.TLabel", background=self.CARD, foreground="#ffffff",
                    font=("Sans", 14, "bold"))
        s.configure("TCheckbutton", background=self.BG, foreground=self.FG)
        s.map("TCheckbutton", background=[("active", self.BG)])
        s.configure("Card.TCheckbutton", background=self.CARD, foreground=self.FG)
        s.map("Card.TCheckbutton", background=[("active", self.CARD)])
        s.configure("Card.TRadiobutton", background=self.CARD, foreground=self.FG)
        s.map("Card.TRadiobutton", background=[("active", self.CARD)])
        s.configure("Horizontal.TScale", background=self.CARD,
                    troughcolor="#252831")
        s.configure("TButton", background="#252831", foreground=self.FG,
                    borderwidth=0, padding=6)
        s.map("TButton", background=[("active", "#333844")])
        s.configure("TNotebook", background=self.BG, borderwidth=0)
        s.configure("TNotebook.Tab", background="#1b1e25", foreground=self.DIM,
                    padding=(14, 6))
        s.map("TNotebook.Tab",
              background=[("selected", self.CARD)], foreground=[("selected", "#ffffff")])
        s.configure("TCombobox", fieldbackground="#252831", background="#252831",
                    foreground=self.FG, arrowcolor=self.FG)
        s.map("TCombobox",
              fieldbackground=[("readonly", "#252831")],
              foreground=[("readonly", self.FG)],
              selectbackground=[("readonly", "#252831")],
              selectforeground=[("readonly", self.FG)])
        # combobox dropdown list colours
        self.option_add("*TCombobox*Listbox.background", "#252831")
        self.option_add("*TCombobox*Listbox.foreground", self.FG)
        self.option_add("*TCombobox*Listbox.selectBackground", self.ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#000000")

    def _set_window_icon(self):
        script_dir = os.path.dirname(os.path.realpath(__file__))
        for path in (
            "/usr/share/icons/hicolor/256x256/apps/fan-hub.png",
            os.path.join(script_dir, "icons", "fan-hub.png"),
            os.path.join(script_dir, "fan-hub.png"),
            "/usr/share/icons/hicolor/256x256/apps/fan-rgb-sync.png",
        ):
            if os.path.exists(path):
                try:
                    self._icon_img = tk.PhotoImage(file=path)
                    self.iconphoto(True, self._icon_img)
                    return
                except tk.TclError:
                    continue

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
        # make sure every currently discovered channel has a config entry
        for cid in self.chans:
            if cid not in cfg["channels"]:
                cfg["channels"][cid] = json.loads(json.dumps(DEFAULT_CHANNELS.get(
                    cid, {"label": cid, "mode": "auto", "manual_percent": 50.0,
                          "min_percent": 25.0, "curve": DEFAULT_CURVE})))
        return cfg

    def save_config(self, *_):
        self.cfg = self._collect()
        try:
            os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.cfg, f, indent=2)
            os.replace(tmp, CONFIG_FILE)
        except OSError as e:
            messagebox.showerror("Save failed", f"Could not write {CONFIG_FILE}:\n{e}")

    def _schedule_save(self, *_):
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except Exception:
                pass
        self._save_job = self.after(250, self._apply)

    def _apply(self, *_):
        self._save_job = None
        self.save_config()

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
            rgb["min_percent"] = float(self.vars["rgb_min_percent"].get())
            rgb["max_percent"] = float(self.vars["rgb_max_percent"].get())
            rgb["min_rpm"] = float(self.vars["rgb_min_rpm"].get())
            rgb["max_rpm"] = float(self.vars["rgb_max_rpm"].get())
            rgb["min_change"] = float(self.vars["rgb_min_change"].get())
            rgb["rpm_source"] = self._disp_to_chan.get(
                self.vars["rpm_source_disp"].get(), rgb.get("rpm_source", "amdgpu:pwm1"))
        except (KeyError, ValueError, tk.TclError):
            pass
        for cid, cs in self.chan_state.items():
            ccfg = cfg["channels"].setdefault(cid, json.loads(json.dumps(
                DEFAULT_CHANNELS.get(cid, {"label": cid, "mode": "auto"}))))
            try:
                ccfg["mode"] = cs["mode"].get() or "auto"
                ccfg["manual_percent"] = float(cs["manual"].get())
                ccfg["min_percent"] = float(cs["min_percent"].get())
                cv = ccfg.setdefault("curve", dict(DEFAULT_CURVE))
                cv["temp"] = cs["temp_id"][0]
                cv["min_temp"] = float(cs["min_temp"].get())
                cv["max_temp"] = float(cs["max_temp"].get())
                cv["min_percent"] = float(cs["cmin"].get())
                cv["max_percent"] = float(cs["cmax"].get())
            except (KeyError, ValueError, tk.TclError):
                pass
        return cfg

    # -- small widgets --
    def _swatch(self, parent, size=30, card=True):
        return tk.Canvas(parent, width=size, height=size, highlightthickness=1,
                         highlightbackground="#333844",
                         bg=self.CARD if card else self.BG)

    @staticmethod
    def _paint_swatch(canvas, color):
        canvas.delete("all")
        canvas.create_rectangle(0, 0, int(canvas["width"]), int(canvas["height"]),
                                fill=color, outline="")

    def _scale(self, parent, label, var, lo, hi, step, unit, width=120, card=True):
        """Compact labelled slider. Returns (frame, value_label)."""
        lab_bg = self.CARD if card else self.BG
        f = tk.Frame(parent, bg=lab_bg)
        f.columnconfigure(0, weight=1)
        ttk.Label(f, text=label, style="CardDim.TLabel" if card else "Dim.TLabel").grid(
            row=0, column=0, sticky="w")
        vlab = ttk.Label(f, text="", style="CardDim.TLabel" if card else "Dim.TLabel")
        vlab.grid(row=0, column=1, sticky="e")

        def fmt(v):
            if step and float(step) < 1 or unit == "s":
                return f"{float(v):.1f}{unit}"
            return f"{int(round(float(v)))}{unit}"

        def on_move(v, vl=vlab, fm=fmt, keyvar=var):
            vl.configure(text=fm(v))
            self._schedule_save()

        sc = ttk.Scale(f, from_=lo, to=hi, variable=var, command=on_move)
        sc.grid(row=1, column=0, columnspan=2, sticky="ew")
        vlab.configure(text=fmt(var.get()))
        if step:
            def snap(_e, v=var, st=step, vl=vlab, fm=fmt):
                try:
                    var.set(round(float(v.get()) / st) * st)
                    vl.configure(text=fm(var.get()))
                except (ValueError, tk.TclError):
                    pass
                self._schedule_save()
            sc.bind("<ButtonRelease-1>", snap)
        return f, vlab, sc

    def _mode_changed(self, cid, save=True):
        cs = self.chan_state[cid]
        mode = cs["mode"].get()
        for w in cs["curve_widgets"]:
            w.state(["!disabled"] if mode == "curve" else ["disabled"])
        cs["manual_scale"].state(["!disabled"] if mode == "manual" else ["disabled"])
        if save:
            self._schedule_save()

    # -- UI --
    def _build_ui(self):
        outer = ttk.Frame(self, padding=(12, 10))
        outer.grid(row=0, column=0, sticky="nsew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        nb = ttk.Notebook(outer)
        nb.grid(row=0, column=0, sticky="nsew")
        self.tab_fans = ttk.Frame(nb, padding=10)
        self.tab_rgb = ttk.Frame(nb, padding=10)
        nb.add(self.tab_fans, text="  Fans  ")
        nb.add(self.tab_rgb, text="  RGB  ")
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)

        self._build_fans_tab()
        self._build_rgb_tab()

        # footer
        footer = ttk.Frame(outer)
        footer.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(footer, text="Reload from disk", command=self._reload).pack(side="left")
        ttk.Button(footer, text="Defaults", command=self._reset).pack(side="left", padx=6)
        ttk.Button(footer, text="Quit", command=self.destroy).pack(side="right")
        self.lbl_service = ttk.Label(footer, text="service: …", style="Dim.TLabel")
        self.lbl_service.pack(side="right", padx=(0, 10))

    def _build_fans_tab(self):
        self.tab_fans.columnconfigure(0, weight=1)
        if not self.chans:
            ttk.Label(self.tab_fans,
                      text="No controllable fan channels found.").grid(row=0, column=0, pady=20)
            return
        for row, cid in enumerate(self.chans):
            self._build_channel_card(self.tab_fans, row, cid)

    def _build_channel_card(self, parent, row, cid):
        ch = self.chans[cid]
        ccfg = self.cfg["channels"].setdefault(cid, json.loads(json.dumps(
            DEFAULT_CHANNELS.get(cid, {"label": cid, "mode": "auto",
                                       "manual_percent": 50.0, "min_percent": 25.0,
                                       "curve": dict(DEFAULT_CURVE)}))))
        label = ccfg.get("label", cid)
        card = tk.Frame(parent, bg=self.CARD, highlightthickness=1,
                        highlightbackground=self.LINE)
        card.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        card.columnconfigure(0, weight=1)

        # header row
        head = tk.Frame(card, bg=self.CARD)
        head.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 2))
        head.columnconfigure(1, weight=1)
        ttk.Label(head, text=label, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(head, text=f"  [{cid}]", style="CardDim.TLabel").grid(row=0, column=1, sticky="w")
        live = ttk.Label(head, text="…", style="CardDim.TLabel")
        live.grid(row=0, column=2, sticky="e")

        # mode radios
        mode_var = tk.StringVar(value=ccfg.get("mode", "auto"))
        mrow = tk.Frame(card, bg=self.CARD)
        mrow.grid(row=1, column=0, sticky="w", padx=10, pady=(0, 4))
        for m, txt in (("auto", "Auto (BIOS)"), ("curve", "Curve"), ("manual", "Manual")):
            ttk.Radiobutton(mrow, text=txt, value=m, variable=mode_var,
                            style="Card.TRadiobutton",
                            command=lambda c=cid: self._mode_changed(c)).pack(side="left", padx=4)

        # curve controls
        cv = ccfg.get("curve", dict(DEFAULT_CURVE))
        cframe = tk.Frame(card, bg=self.CARD)
        cframe.grid(row=2, column=0, sticky="ew", padx=12, pady=(2, 4))
        cframe.columnconfigure(1, weight=1)
        cframe.columnconfigure(3, weight=1)

        # temp combobox
        temp_disps = [self._temp_display(t) for t in sorted(self.temps)]
        self._temp_disp_to_id = {self._temp_display(t): t for t in self.temps}
        self._temp_disp_to_id.update(getattr(self, "_temp_disp_to_id", {}))
        ttk.Label(cframe, text="Temp source", style="CardDim.TLabel").grid(
            row=0, column=0, sticky="w")
        cur_tid = cv.get("temp", "k10temp:temp1")
        cur_disp = self._temp_display(cur_tid)
        if cur_disp not in temp_disps:
            temp_disps = temp_disps + [cur_disp]
        temp_disp_var = tk.StringVar(value=cur_disp)
        temp_combo = ttk.Combobox(cframe, textvariable=temp_disp_var, values=temp_disps,
                                  state="readonly", width=30)
        temp_combo.grid(row=0, column=1, columnspan=3, sticky="ew", padx=(8, 0))

        # scales
        v_min_temp = tk.DoubleVar(value=float(cv.get("min_temp", 45)))
        v_max_temp = tk.DoubleVar(value=float(cv.get("max_temp", 80)))
        v_cmin = tk.DoubleVar(value=float(cv.get("min_percent", 30)))
        v_cmax = tk.DoubleVar(value=float(cv.get("max_percent", 100)))

        w_cur = []
        f, _, sc = self._scale(cframe, "Start temp", v_min_temp, 20, 90, 1, "°C")
        f.grid(row=1, column=0, columnspan=2, sticky="ew", padx=(0, 8), pady=(4, 0))
        w_cur.append(sc)
        f, _, sc = self._scale(cframe, "Full temp", v_max_temp, 30, 100, 1, "°C")
        f.grid(row=1, column=2, columnspan=2, sticky="ew", pady=(4, 0))
        w_cur.append(sc)
        f, _, sc = self._scale(cframe, "Min speed", v_cmin, SAFETY_MIN, 100, 1, "%")
        f.grid(row=2, column=0, columnspan=2, sticky="ew", padx=(0, 8), pady=(2, 0))
        w_cur.append(sc)
        f, _, sc = self._scale(cframe, "Max speed", v_cmax, SAFETY_MIN, 100, 1, "%")
        f.grid(row=2, column=2, columnspan=2, sticky="ew", pady=(2, 0))
        w_cur.append(sc)
        w_cur.append(temp_combo)

        # manual control
        v_manual = tk.DoubleVar(value=float(ccfg.get("manual_percent", 50)))
        v_minpct = tk.DoubleVar(value=float(ccfg.get("min_percent", 25)))
        mframe = tk.Frame(card, bg=self.CARD)
        mframe.grid(row=3, column=0, sticky="ew", padx=12, pady=(2, 8))
        mframe.columnconfigure(1, weight=1)
        mframe.columnconfigure(3, weight=1)
        f, _, mscale = self._scale(mframe, "Manual speed", v_manual, SAFETY_MIN, 100, 1, "%")
        f.grid(row=0, column=0, columnspan=2, sticky="ew", padx=(0, 8))
        f, _, minpct_scale = self._scale(mframe, "Safety floor", v_minpct, SAFETY_MIN, 100, 1, "%")
        f.grid(row=0, column=2, columnspan=2, sticky="ew")

        cs = {
            "mode": mode_var, "manual": v_manual, "min_percent": v_minpct,
            "min_temp": v_min_temp, "max_temp": v_max_temp,
            "cmin": v_cmin, "cmax": v_cmax,
            "temp_disp": temp_disp_var, "temp_id": [cv.get("temp", "k10temp:temp1")],
            "curve_widgets": w_cur, "manual_scale": mscale,
            "live": live, "card": card,
        }
        self.chan_state[cid] = cs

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

    def _build_rgb_tab(self):
        self.tab_rgb.columnconfigure(0, weight=1)
        rgb = self.cfg["rgb"]

        # status card
        card = tk.Frame(self.tab_rgb, bg=self.CARD, highlightthickness=1,
                        highlightbackground=self.LINE)
        card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        card.columnconfigure(1, weight=1)
        self.lbl_rpm = ttk.Label(card, text="— RPM", style="Big.TLabel")
        self.lbl_rpm.grid(row=0, column=0, sticky="w", padx=12, pady=(8, 0))
        self.lbl_pct = ttk.Label(card, text="—%", style="Big.TLabel")
        self.lbl_pct.grid(row=0, column=1, sticky="w", padx=12, pady=(8, 0))
        self.sw_status = self._swatch(card, 30)
        self.sw_status.grid(row=0, column=2, sticky="e", padx=12, pady=(8, 0))
        self.lbl_color = ttk.Label(card, text="#------", style="CardDim.TLabel")
        self.lbl_color.grid(row=1, column=2, sticky="e", padx=12, pady=(0, 8))

        # toggles
        toggles = ttk.Frame(self.tab_rgb)
        toggles.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self.var_rgb_enabled = tk.BooleanVar(value=bool(rgb.get("enabled", True)))
        self.var_rgb_override = tk.BooleanVar(value=bool(rgb.get("override", False)))
        ttk.Checkbutton(toggles, text="Sync RGB brightness to fan RPM",
                        variable=self.var_rgb_enabled,
                        command=self._schedule_save).grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(toggles, text="Override (fixed colour)",
                        variable=self.var_rgb_override,
                        command=self._schedule_save).grid(row=1, column=0, sticky="w", pady=(4, 0))

        # colours
        cols = ttk.LabelFrame(self.tab_rgb, text="Colours", padding=10)
        cols.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(cols, text="Base colour (max speed)").grid(row=0, column=0, sticky="w")
        self.sw_base = self._swatch(cols, 28, card=False)
        self.sw_base.grid(row=0, column=1, padx=8)
        ttk.Button(cols, text="Pick…", command=self._pick_base).grid(row=0, column=2)
        ttk.Label(cols, text="Override colour").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.sw_over = self._swatch(cols, 28, card=False)
        self.sw_over.grid(row=1, column=1, padx=8, pady=(8, 0))
        ttk.Button(cols, text="Pick…", command=self._pick_override).grid(row=1, column=2, pady=(8, 0))
        self._paint_swatch(self.sw_base, rgb.get("base_color", "#FF6600"))
        self._paint_swatch(self.sw_over, rgb.get("override_color", "#FFFFFF"))

        # curve
        curve = ttk.LabelFrame(self.tab_rgb, text="Brightness curve", padding=10)
        curve.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        curve.columnconfigure(1, weight=1)
        curve.columnconfigure(3, weight=1)

        v1 = tk.DoubleVar(value=float(rgb.get("min_percent", 10)))
        v2 = tk.DoubleVar(value=float(rgb.get("max_percent", 100)))
        v3 = tk.DoubleVar(value=float(rgb.get("min_rpm", 0)))
        v4 = tk.DoubleVar(value=float(rgb.get("max_rpm", 3300)))
        self.vars.update({"rgb_min_percent": v1, "rgb_max_percent": v2,
                          "rgb_min_rpm": v3, "rgb_max_rpm": v4})
        f, _, _ = self._scale(curve, "Idle brightness", v1, 0, 100, 1, "%", card=False)
        f.grid(row=0, column=0, columnspan=2, sticky="ew", padx=(0, 8))
        f, _, _ = self._scale(curve, "Max brightness", v2, 0, 100, 1, "%", card=False)
        f.grid(row=0, column=2, columnspan=2, sticky="ew")
        f, _, _ = self._scale(curve, "Idle RPM", v3, 0, 6000, 1, "", card=False)
        f.grid(row=1, column=0, columnspan=2, sticky="ew", padx=(0, 8), pady=(4, 0))
        f, _, _ = self._scale(curve, "Max RPM", v4, 500, 6000, 1, "", card=False)
        f.grid(row=1, column=2, columnspan=2, sticky="ew", pady=(4, 0))

        # rpm source
        self._disp_to_chan = {}
        self._chan_to_disp = {}
        src_disps = []
        for cid in self.chans:
            ccfg = self.cfg["channels"].get(cid, {})
            d = f"{ccfg.get('label', cid)} [{cid}]"
            self._disp_to_chan[d] = cid
            self._chan_to_disp[cid] = d
            src_disps.append(d)
        cur_src = rgb.get("rpm_source", "amdgpu:pwm1")
        if cur_src not in self._chan_to_disp and src_disps:
            cur_src = self.chans and list(self.chans)[0] or cur_src
        cur_disp = self._chan_to_disp.get(cur_src, cur_src)
        if cur_disp not in src_disps:
            src_disps.append(cur_disp)
            self._disp_to_chan[cur_disp] = cur_src
        src_var = tk.StringVar(value=cur_disp)
        self.vars["rpm_source_disp"] = src_var
        ttk.Label(curve, text="RPM source", style="Dim.TLabel").grid(
            row=2, column=0, sticky="w", pady=(8, 0))
        combo = ttk.Combobox(curve, textvariable=src_var, values=src_disps,
                             state="readonly", width=30)
        combo.grid(row=2, column=1, columnspan=3, sticky="ew", padx=(8, 0), pady=(8, 0))
        combo.bind("<<ComboboxSelected>>", self._schedule_save)

        # updates
        upd = ttk.LabelFrame(self.tab_rgb, text="Updates", padding=10)
        upd.grid(row=4, column=0, sticky="ew")
        upd.columnconfigure(1, weight=1)
        upd.columnconfigure(3, weight=1)
        vp = tk.DoubleVar(value=float(self.cfg.get("poll_interval", 2.0)))
        vc = tk.DoubleVar(value=float(rgb.get("min_change", 4)))
        self.vars.update({"poll_interval": vp, "rgb_min_change": vc})
        f, _, _ = self._scale(upd, "Sample period", vp, 0.5, 10.0, 0.5, "s", card=False)
        f.grid(row=0, column=0, columnspan=2, sticky="ew", padx=(0, 8))
        f, _, _ = self._scale(upd, "Brightness step", vc, 0, 20, 1, "%", card=False)
        f.grid(row=0, column=2, columnspan=2, sticky="ew")

    # -- events --
    def _pick_base(self):
        _, hexc = colorchooser.askcolor(initialcolor=self.cfg["rgb"].get("base_color", "#FF6600"),
                                        title="Base colour (max speed)", parent=self)
        if hexc:
            self.cfg["rgb"]["base_color"] = hexc.upper()
            self._paint_swatch(self.sw_base, self.cfg["rgb"]["base_color"])
            self._apply()

    def _pick_override(self):
        _, hexc = colorchooser.askcolor(initialcolor=self.cfg["rgb"].get("override_color", "#FFFFFF"),
                                        title="Override colour", parent=self)
        if hexc:
            self.cfg["rgb"]["override_color"] = hexc.upper()
            self._paint_swatch(self.sw_over, self.cfg["rgb"]["override_color"])
            self._apply()

    def _reload(self):
        self.chans, self.temps = discover()
        self.cfg = self.load_config()
        # rebuild tabs so widgets reflect reloaded config
        for child in list(self.tab_fans.winfo_children()):
            child.destroy()
        for child in list(self.tab_rgb.winfo_children()):
            child.destroy()
        self.chan_state = {}
        self._build_fans_tab()
        self._build_rgb_tab()
        self._last_mtime = self.config_mtime()

    def _reset(self):
        self.cfg = json.loads(json.dumps(DEFAULTS))
        self._reload()

    def config_mtime(self):
        try:
            return os.stat(CONFIG_FILE).st_mtime
        except OSError:
            return None

    # -- live loop --
    def _compute_preview(self, cid, rpm, temps):
        cs = self.chan_state[cid]
        ccfg = self.cfg["channels"].get(cid, {})
        mode = cs["mode"].get()
        if mode == "auto":
            return None, None
        floor = max(SAFETY_MIN, float(cs["min_percent"].get() or SAFETY_MIN))
        if mode == "manual":
            return max(floor, min(100.0, float(cs["manual"].get()))), None
        tid = cs["temp_id"][0]
        t = temps.get(tid)
        if t is None:
            return None, None
        lo, hi = float(cs["min_temp"].get()), float(cs["max_temp"].get())
        if hi <= lo:
            hi = lo + 1
        ratio = max(0.0, min(1.0, (t["value"] - lo) / (hi - lo)))
        mn, mx = float(cs["cmin"].get()), float(cs["cmax"].get())
        pct = max(floor, min(100.0, mn + (mx - mn) * ratio))
        return pct, t["value"]

    def _tick(self):
        self.chans, self.temps = discover()

        for cid, cs in self.chan_state.items():
            ch = self.chans.get(cid)
            if ch:
                rpm = ch["rpm"]
                en = read_int(ch["enable_path"])
                pwm = read_int(ch["pwm_path"])
                pwm_pct = (pwm / ch["pwm_max"] * 100.0) if (pwm is not None and en == 1) else None
            else:
                rpm, pwm_pct = None, None
            mode = cs["mode"].get()
            pct, temp_v = self._compute_preview(cid, rpm, self.temps)
            bits = [f"{rpm} RPM" if rpm is not None else "— RPM"]
            if pwm_pct is not None:
                bits.append(f"PWM {pwm_pct:.0f}%")
            if temp_v is not None:
                bits.append(f"{temp_v:.1f}°C")
            if pct is not None:
                bits.append(f"→ {pct:.0f}%")
            elif mode == "auto":
                bits.append("BIOS auto")
            cs["live"].configure(text="  ·  ".join(bits))

        # RGB tab
        rgb = self.cfg["rgb"]
        src = rgb.get("rpm_source")
        try:
            src = self._disp_to_chan.get(self.vars["rpm_source_disp"].get(), src)
        except (KeyError, tk.TclError):
            pass
        ch = self.chans.get(src)
        rpm = ch["rpm"] if ch else None
        # reflect widget edits before debounce fires
        preview_rgb = dict(rgb)
        try:
            preview_rgb["enabled"] = bool(self.var_rgb_enabled.get())
            preview_rgb["override"] = bool(self.var_rgb_override.get())
            for k, vk in (("min_percent", "rgb_min_percent"), ("max_percent", "rgb_max_percent"),
                          ("min_rpm", "rgb_min_rpm"), ("max_rpm", "rgb_max_rpm")):
                preview_rgb[k] = float(self.vars[vk].get())
        except (KeyError, ValueError, tk.TclError):
            pass
        pct, color = compute_rgb_target(preview_rgb, rpm)
        self.lbl_rpm.configure(text=f"{rpm if rpm is not None else '—'} RPM")
        self.lbl_pct.configure(text=f"{pct:.0f}%")
        self.lbl_color.configure(text=color)
        self._paint_swatch(self.sw_status, color)

        # service state every ~3 s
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
            self.lbl_service.configure(
                text="service: active" + ("" if preview_rgb.get("enabled", True) else " (RGB paused)"),
                foreground="#7ddc8f")
        else:
            self.lbl_service.configure(text=f"service: {st}", foreground="#ff8080")

        # external config edits
        mt = self.config_mtime()
        if mt != self._last_mtime and self._save_job is None:
            self._last_mtime = mt
            self.chans, self.temps = discover()
            self.cfg = self.load_config()
            for child in list(self.tab_fans.winfo_children()):
                child.destroy()
            for child in list(self.tab_rgb.winfo_children()):
                child.destroy()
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
