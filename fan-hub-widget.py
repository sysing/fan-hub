#!/usr/bin/env python3
"""
fan-hub-widget.py — compact always-on-top desktop widget for Fan Hub.

Shows live RPM and PWM duty for every controllable fan channel
(CPU / case / GPU). Drag anywhere to move it, double-click (or right-click
→ Open Fan Hub) to open the main control panel, right-click → Quit.

Reads hwmon sysfs directly, so it works without root or the daemon and
does not touch any hardware. Position is saved to
~/.config/fan-hub/widget.json.
"""

import glob
import json
import os
import re
import subprocess
import tkinter as tk

CONFIG_FILE = os.environ.get(
    "FAN_HUB_CONFIG",
    os.path.join(os.path.expanduser("~"), ".config", "fan-hub", "config.json"),
)
POS_FILE = os.path.join(os.path.dirname(CONFIG_FILE), "widget.json")
DEFAULT_LABELS = {
    "nct6792:pwm1": "CPU",
    "nct6792:pwm2": "CASE",
    "amdgpu:pwm1": "GPU",
}
CHANNEL_COLORS = ["#4da6ff", "#7ddc8f", "#ffb84d", "#c46bff", "#ff5a5a"]
BG = "#16181d"
CARD = "#1e2129"
LINE = "#2a2e39"
FG = "#e6e6e6"
DIM = "#8a93a6"
WIDTH = 230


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
    """Return ordered list of fan channel dicts from /sys/class/hwmon."""
    chans = []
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
            chans.append({
                "id": f"{name}:pwm{idx}",
                "name": name,
                "fan_path": path,
                "pwm_path": pwm,
                "enable_path": enable,
                "pwm_max": read_int(pwm + "_max") or 255,
                "fan_max": read_int(path.replace("_input", "_max")),
                "rpm": rpm,
            })
    return chans


def temp_summary():
    """Return (cpu_temp_c, gpu_temp_c) from hwmon (one temp each)."""
    cpu = None
    gpu = None
    for h in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = read_str(os.path.join(h, "name"))
        if name == "k10temp":
            v = read_int(os.path.join(h, "temp1_input"))
            if v is not None:
                cpu = v / 1000.0
        elif name == "amdgpu":
            v = read_int(os.path.join(h, "temp1_input"))
            if v is not None:
                gpu = v / 1000.0
    return cpu, gpu


def read_cpu_stat(path="/proc/stat"):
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
    if not prev or not cur:
        return None
    dt = cur[0] - prev[0]
    di = cur[1] - prev[1]
    if dt <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * (dt - di) / dt))


def read_gpu_busy():
    for path in sorted(glob.glob("/sys/class/drm/card*/device/gpu_busy_percent")):
        try:
            with open(path) as f:
                return max(0, min(100, int(f.read().strip())))
        except (OSError, ValueError):
            continue
    return None


def format_temps(cpu, gpu, cpu_use=None, gpu_use=None):
    """Compact temperature + utilisation line for the widget header."""
    parts = []
    if cpu is not None:
        s = f"CPU {cpu:.0f}°C"
        if cpu_use is not None:
            s += f" {cpu_use:.0f}%"
        parts.append(s)
    if gpu is not None:
        s = f"GPU {gpu:.0f}°C"
        if gpu_use is not None:
            s += f" {gpu_use}%"
        parts.append(s)
    return "   ".join(parts)


def load_labels():
    labels = dict(DEFAULT_LABELS)
    try:
        with open(CONFIG_FILE) as f:
            cfg = json.load(f)
        for cid, c in (cfg.get("channels") or {}).items():
            if isinstance(c, dict) and c.get("label"):
                labels[cid] = c["label"]
    except (OSError, ValueError):
        pass
    return labels


def parse_monitors(text):
    """Parse `xrandr --listmonitors` into (x, y, w, h, primary) tuples."""
    monitors = []
    pattern = re.compile(
        r"^\s*\d+:\s+\+?(\*)?\S+\s+"
        r"(\d+)(?:/\d+)?x(\d+)(?:/\d+)?\+(-?\d+)\+(-?\d+)")
    for line in text.splitlines():
        m = pattern.match(line)
        if not m:
            continue
        w, h, x, y = (int(m.group(i)) for i in (2, 3, 4, 5))
        monitors.append((x, y, w, h, bool(m.group(1))))
    return monitors


def query_monitors():
    """Return monitor rectangles from xrandr, or [] if unavailable."""
    try:
        res = subprocess.run(
            ["xrandr", "--listmonitors"], capture_output=True, text=True,
            timeout=2)
        if res.returncode == 0:
            return parse_monitors(res.stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def resolve_position(monitors, fallback, saved, w, h):
    """Pick an on-screen top-left for the widget on a (possibly irregular)
    multi-monitor layout. Invalid/offscreen saved positions fall back to the
    top-right of the primary monitor."""
    if not monitors:
        monitors = [(fallback[0], fallback[1], fallback[2], fallback[3],
                     True)]
    primary = next((m for m in monitors if m[4]), monitors[0])
    mx, my, mw, mh, _ = primary
    default = (mx + max(0, mw - w - 24), my + 24)
    if saved is None:
        return default
    sx, sy = saved
    for mx, my, mw, mh, _ in monitors:
        if mx <= sx < mx + mw and my <= sy < my + mh:
            return (max(mx, min(sx, mx + mw - w)),
                    max(my, min(sy, my + mh - h)))
    return default


class FanWidget(tk.Tk):
    def __init__(self):
        super().__init__(className="fan-hub-widget")
        self.title("Fan Hub Widget")
        self.overrideredirect(True)
        self.configure(bg=LINE)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        self._set_window_icon()

        self._drag_off = (0, 0)
        self._moved = False
        self.hidden = set()
        self._rows = {}
        self._labels = load_labels()

        self.body = tk.Frame(self, bg=BG)
        self.body.pack(fill="both", expand=True, padx=1, pady=1)

        self._build()
        self._show_all()
        self._restore_pos()
        self._tick()

    # -- window helpers --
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
                    return
                except tk.TclError:
                    continue

    def _fit_height(self):
        """Resize the window to fit its current content, keeping position."""
        self.update_idletasks()
        h = max(60, self.body.winfo_reqheight())
        self.geometry(f"{WIDTH}x{h}+{self.winfo_x()}+{self.winfo_y()}")

    def _restore_pos(self):
        self.update_idletasks()
        w, h = WIDTH, max(60, self.body.winfo_reqheight())
        pos = None
        try:
            with open(POS_FILE) as f:
                p = json.load(f)
            pos = (int(p["x"]), int(p["y"]))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        fallback = (0, 0, self.winfo_screenwidth(), self.winfo_screenheight())
        x, y = resolve_position(query_monitors(), fallback, pos, w, h)
        self.geometry(f"{w}x{h}+{x}+{y}")

    def _save_pos(self):
        try:
            os.makedirs(os.path.dirname(POS_FILE), exist_ok=True)
            with open(POS_FILE, "w") as f:
                json.dump({"x": self.winfo_x(), "y": self.winfo_y()}, f)
        except OSError:
            pass

    # -- drag --
    def _press(self, e):
        self._drag_off = (e.x_root - self.winfo_x(), e.y_root - self.winfo_y())
        self._moved = False

    def _drag(self, e):
        x = e.x_root - self._drag_off[0]
        y = e.y_root - self._drag_off[1]
        self.geometry(f"+{x}+{y}")
        self._moved = True

    def _release(self, e):
        if self._moved:
            self._save_pos()

    # -- menu --
    def _popup(self, e):
        m = tk.Menu(self, tearoff=0, bg=CARD, fg=FG,
                    activebackground="#333844", activeforeground=FG)
        m.add_command(label="Edit…", command=self._open_main)
        m.add_separator()
        m.add_command(label="Quit widget", command=self.destroy)
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    def _open_main(self):
        try:
            subprocess.Popen(["fan-hub-gui"], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    # -- build --
    def _build(self):
        # header
        head = tk.Frame(self.body, bg=BG)
        head.pack(fill="x", padx=10, pady=(7, 2))
        title = tk.Label(head, text="FAN HUB", bg=BG, fg=DIM,
                         font=("Sans", 8, "bold"))
        title.pack(side="left")
        edit_btn = tk.Button(head, text="✎ Edit", command=self._open_main,
                             bg=CARD, fg="#4da6ff", activebackground="#333844",
                             activeforeground="#7dbbff", relief="flat", bd=0,
                             font=("Sans", 8, "bold"), padx=8, pady=1,
                             cursor="hand2", highlightthickness=0)
        edit_btn.pack(side="right")
        self.lbl_temps = tk.Label(self.body, text="", bg=BG, fg=DIM,
                                  font=("Sans", 8))
        self.lbl_temps.pack(anchor="w", padx=10, pady=(0, 2))
        for w in (head, title, self.lbl_temps, self.body):
            w.bind("<Button-1>", self._press)
            w.bind("<B1-Motion>", self._drag)
            w.bind("<ButtonRelease-1>", self._release)
            w.bind("<Button-3>", self._popup)

        self.rows_frame = tk.Frame(self.body, bg=BG)
        self.rows_frame.pack(fill="x", padx=10, pady=(0, 8))

    def _show_all(self):
        for w in self.rows_frame.winfo_children():
            w.destroy()
        self._rows.clear()
        self.hidden.clear()
        chans = discover()
        for i, ch in enumerate(chans):
            self._make_row(i, ch)
        if self.winfo_exists():
            self._fit_height()

    def _make_row(self, i, ch):
        cid = ch["id"]
        color = CHANNEL_COLORS[i % len(CHANNEL_COLORS)]
        row = tk.Frame(self.rows_frame, bg=BG)
        row.pack(fill="x", pady=(3, 0))
        label = self._labels.get(cid, ch["name"])

        name = tk.Label(row, text=label, bg=BG, fg=self._color_for(i),
                        font=("Sans", 9, "bold"), anchor="w", width=7)
        name.pack(side="left")
        rpm = tk.Label(row, text="— RPM", bg=BG, fg=FG,
                       font=("Sans", 10, "bold"), anchor="e")
        rpm.pack(side="right")

        bar_bg = tk.Canvas(row, width=64, height=6, bg="#252831",
                           highlightthickness=0, bd=0)
        bar_bg.pack(side="right", padx=(0, 6))
        fill = bar_bg.create_rectangle(0, 0, 0, 6, fill=color, outline="")

        self._rows[cid] = {
            "row": row, "name": name, "rpm": rpm,
            "bar": bar_bg, "fill": fill, "color": color,
        }
        for w in (row, name, rpm, bar_bg):
            w.bind("<Button-1>", self._press)
            w.bind("<B1-Motion>", self._drag)
            w.bind("<ButtonRelease-1>", self._release)
            w.bind("<Button-3>", self._popup)
            w.bind("<Double-Button-1>", lambda e: self._open_main())

    @staticmethod
    def _color_for(i):
        return CHANNEL_COLORS[i % len(CHANNEL_COLORS)]

    # -- live update --
    def _tick(self):
        try:
            cpu_t, gpu_t = temp_summary()
            stat = read_cpu_stat()
            cpu_use = cpu_usage_percent(getattr(self, "_cpu_prev", None), stat)
            self._cpu_prev = stat
            gpu_use = read_gpu_busy()
            self.lbl_temps.configure(
                text=format_temps(cpu_t, gpu_t, cpu_use, gpu_use))
        except Exception:
            pass
        chans = {c["id"]: c for c in discover()}
        # re-create rows if hardware appeared/disappeared
        if set(chans) != set(self._rows) and self.hidden == set():
            self._labels = load_labels()
            self._show_all()
        for i, (cid, r) in enumerate(self._rows.items()):
            ch = chans.get(cid)
            if not ch:
                r["rpm"].configure(text="— RPM")
                r["bar"].coords(r["fill"], 0, 0, 0, 6)
                continue
            rpm = ch["rpm"]
            r["rpm"].configure(text=f"{rpm} RPM")
            pwm = read_int(ch["pwm_path"])
            duty = 0.0
            if pwm is not None:
                duty = max(0.0, min(1.0, pwm / float(ch["pwm_max"])))
            elif rpm and ch.get("fan_max"):
                duty = max(0.0, min(1.0, rpm / float(ch["fan_max"])))
            r["bar"].coords(r["fill"], 0, 0, int(64 * duty), 6)
        self.after(1000, self._tick)


def main():
    app = FanWidget()
    app.mainloop()


if __name__ == "__main__":
    main()
