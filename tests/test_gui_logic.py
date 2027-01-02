#!/usr/bin/env python3
"""Tests for Fan Hub GUI logic (fan-hub-gui.py)."""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, str(ROOT / filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hub = load_module("fan_hub_daemon", "fan-hub.py")
gui = load_module("fan_hub_gui", "fan-hub-gui.py")


class RgbParityTests(unittest.TestCase):
    """The GUI preview must match what the daemon will actually apply."""

    def base_rgb(self, **kw):
        rgb = json.loads(json.dumps(gui.DEFAULT_RGB))
        rgb.update(kw)
        return rgb

    def assertSameTarget(self, rgb, rpm):
        """GUI colours carry a leading '#', daemon colours are bare hex."""
        g_pct, g_color = gui.compute_rgb_target(rgb, rpm)
        d_pct, d_color = hub.rgb_target(rgb, rpm)
        self.assertAlmostEqual(g_pct, d_pct, msg=f"rpm={rpm}")
        self.assertEqual(g_color.lstrip("#").upper(), d_color.upper(),
                         msg=f"rpm={rpm}")

    def test_sync_mode_matches_daemon(self):
        for rpm in (0, 500, 1650, 3000, 3300):
            rgb = self.base_rgb(enabled=True, base_color="#FF6600",
                                min_percent=10, max_percent=100,
                                min_rpm=0, max_rpm=3300, min_change=4)
            self.assertSameTarget(rgb, rpm)

    def test_fixed_mode_matches_daemon(self):
        for pct in (0, 13, 50, 100):
            rgb = self.base_rgb(enabled=False, fixed_percent=pct,
                                base_color="#3366CC")
            self.assertSameTarget(rgb, 1234)

    def test_override_matches_daemon(self):
        rgb = self.base_rgb(enabled=False, fixed_percent=0, override=True,
                            override_color="#ABCDEF")
        self.assertSameTarget(rgb, 0)

    def test_default_rgb_keys_in_sync(self):
        self.assertEqual(set(gui.DEFAULT_RGB), set(hub.DEFAULT_RGB))

    def test_parse_hex_safe(self):
        self.assertEqual(gui.parse_hex_safe("#FF6600"), (255, 102, 0))
        self.assertEqual(gui.parse_hex_safe("nope", "#010203"), (1, 2, 3))

    def test_rgb_to_hex(self):
        self.assertEqual(gui.rgb_to_hex((255, 0, 128)), "#FF0080")
        self.assertEqual(gui.rgb_to_hex((-5, 300, 17)), "#00FF11")


class HardwareInfoTests(unittest.TestCase):
    def test_parse_gpu_model_amd(self):
        out = ("0c:00.0 VGA compatible controller: Advanced Micro Devices, Inc. "
               "[AMD/ATI] Navi 22 [Radeon RX 6700/6700 XT/6750 XT / 6800M/6850M XT] "
               "(rev c1)\n")
        self.assertEqual(gui.parse_gpu_model(out),
                         "Navi 22 [Radeon RX 6700/6700 XT/6750 XT / 6800M/6850M XT]")

    def test_parse_gpu_model_nvidia(self):
        out = "01:00.0 VGA compatible controller: NVIDIA Corporation GA104 [GeForce RTX 3070]\n"
        self.assertEqual(gui.parse_gpu_model(out),
                         "GA104 [GeForce RTX 3070]")

    def test_parse_gpu_model_intel_3d(self):
        out = "00:02.0 3D controller: Intel Corporation Device 1234\n"
        self.assertEqual(gui.parse_gpu_model(out), "Device 1234")

    def test_parse_gpu_model_none(self):
        self.assertEqual(gui.parse_gpu_model("00:00.0 Host bridge: Foo\n"), "")
        self.assertEqual(gui.parse_gpu_model(""), "")

    def test_read_cpu_model(self):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
        try:
            tmp.write("processor\t: 0\nvendor_id\t: GenuineIntel\n"
                      "model name\t: AMD Ryzen 5 3600 6-Core Processor\n")
            tmp.close()
            self.assertEqual(gui.read_cpu_model(tmp.name),
                             "AMD Ryzen 5 3600 6-Core Processor")
            self.assertEqual(gui.read_cpu_model(tmp.name + ".missing"), "CPU")
        finally:
            os.unlink(tmp.name)

    def test_read_cpu_stat_and_usage(self):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".stat", delete=False)
        try:
            tmp.write("cpu  100 0 50 850 0 0 0 0 0 0\n"
                      "cpu0 50 0 25 425 0 0 0 0 0 0\n")
            tmp.close()
            stat = gui.read_cpu_stat(tmp.name)
            self.assertEqual(stat, (1000, 850))
            self.assertAlmostEqual(gui.cpu_usage_percent(stat, (1100, 870)), 80.0)
            self.assertIsNone(gui.cpu_usage_percent(None, stat))
            self.assertIsNone(gui.cpu_usage_percent(stat, stat))
            self.assertIsNone(gui.read_cpu_stat(tmp.name + ".missing"))
        finally:
            os.unlink(tmp.name)

    def test_read_gpu_busy(self):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".busy", delete=False)
        try:
            tmp.write("37\n")
            tmp.close()
            with mock.patch.object(gui.glob, "glob", return_value=[tmp.name]):
                self.assertEqual(gui.read_gpu_busy(), 37)
            with mock.patch.object(gui.glob, "glob", return_value=[]):
                self.assertIsNone(gui.read_gpu_busy())
        finally:
            os.unlink(tmp.name)

    def test_icon_assets_exist(self):
        for name in ("fan-hub.png", "fan-hub.svg", "fan-hub-cpu.png",
                     "fan-hub-cpu.svg", "fan-hub-gpu.png", "fan-hub-gpu.svg"):
            self.assertTrue((ROOT / "icons" / name).exists(), name)

    def test_cpu_gpu_temp_text(self):
        temps = {
            "k10temp:temp1": {"id": "k10temp:temp1", "name": "k10temp",
                              "label": "Tctl", "value": 45.0},
            "k10temp:temp3": {"id": "k10temp:temp3", "name": "k10temp",
                              "label": "Tccd1", "value": 47.0},
            "amdgpu:temp1": {"id": "amdgpu:temp1", "name": "amdgpu",
                             "label": "edge", "value": 49.0},
            "amdgpu:temp2": {"id": "amdgpu:temp2", "name": "amdgpu",
                             "label": "junction", "value": 60.0},
            "amdgpu:temp3": {"id": "amdgpu:temp3", "name": "amdgpu",
                             "label": "mem", "value": 56.0},
        }
        cpu, gpu = gui.cpu_gpu_temp_text(temps)
        self.assertEqual(cpu, "45°C")     # single temp: Tctl
        self.assertEqual(gpu, "49°C")     # single temp: edge

    def test_cpu_gpu_temp_text_fallback(self):
        temps = {
            "nct6792:temp2": {"id": "nct6792:temp2", "name": "nct6792",
                              "label": "CPUTIN", "value": 36.0},
        }
        cpu, gpu = gui.cpu_gpu_temp_text(temps)
        self.assertEqual(cpu, "36°C")     # fallback CPUTIN
        self.assertEqual(gpu, "—")
        self.assertEqual(gui.cpu_gpu_temp_text({}), ("—", "—"))


class WidgetHelperTests(unittest.TestCase):
    def setUp(self):
        self.widget = load_module("fan_hub_widget", "fan-hub-widget.py")

    def test_format_temps(self):
        self.assertEqual(self.widget.format_temps(45.2, 49.6),
                         "CPU 45°C   GPU 50°C")
        self.assertEqual(self.widget.format_temps(None, None), "")
        self.assertEqual(self.widget.format_temps(50.0, None), "CPU 50°C")
        self.assertEqual(self.widget.format_temps(None, 40.0), "GPU 40°C")

    def test_format_temps_with_usage(self):
        self.assertEqual(self.widget.format_temps(45.2, 49.6, 23.4, 51),
                         "CPU 45°C 23%   GPU 50°C 51%")
        self.assertEqual(self.widget.format_temps(45.0, None, 10, None),
                         "CPU 45°C 10%")

    def test_cpu_usage_math(self):
        self.assertAlmostEqual(
            self.widget.cpu_usage_percent((1000, 850), (1100, 870)), 80.0)
        self.assertIsNone(self.widget.cpu_usage_percent(None, (1, 1)))
        self.assertIsNone(self.widget.cpu_usage_percent((5, 1), (5, 2)))

    def test_parse_monitors(self):
        text = ("Monitors: 2\n"
                " 0: +*DP-3 2560/597x1440/336+1080+304  DP-3\n"
                " 1: +HDMI-A-1 1080/527x1920/296+0+0  HDMI-A-1\n")
        self.assertEqual(self.widget.parse_monitors(text), [
            (1080, 304, 2560, 1440, True),
            (0, 0, 1080, 1920, False),
        ])

    def test_resolve_position_defaults_to_primary_monitor(self):
        monitors = [(1080, 304, 2560, 1440, True),
                    (0, 0, 1080, 1920, False)]
        # The virtual-screen top-right (3386, 24) is dead space between
        # monitors here; default placement must stay inside the primary.
        self.assertEqual(
            self.widget.resolve_position(
                monitors, (0, 0, 3640, 1920), None, 230, 137),
            (3386, 328))

    def test_resolve_position_saved_position(self):
        monitors = [(1080, 304, 2560, 1440, True),
                    (0, 0, 1080, 1920, False)]
        # Valid secondary-monitor position is preserved.
        self.assertEqual(
            self.widget.resolve_position(
                monitors, (0, 0, 3640, 1920), (10, 100), 230, 137),
            (10, 100))
        # Position in dead space falls back to primary top-right.
        self.assertEqual(
            self.widget.resolve_position(
                monitors, (0, 0, 3640, 1920), (3386, 24), 230, 137),
            (3386, 328))
        # Partially off-screen on a valid monitor gets clamped there.
        self.assertEqual(
            self.widget.resolve_position(
                monitors, (0, 0, 3640, 1920), (1000, 100), 230, 137),
            (850, 100))

    def test_resolve_position_without_xrandr(self):
        self.assertEqual(
            self.widget.resolve_position(
                [], (0, 0, 3640, 1920), (3400, 1800), 230, 137),
            (3400, 1783))


class GuiIntegrationTests(unittest.TestCase):
    """Instantiate the GUI against a fake hwmon tree (needs a display)."""

    def setUp(self):
        if not os.environ.get("DISPLAY"):
            self.skipTest("no DISPLAY")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_file = os.path.join(self.tmp.name, "config.json")

        self.chans = {
            "fake:pwm1": {
                "id": "fake:pwm1", "name": "fake", "fan_path": "/dev/null",
                "pwm_path": "/dev/null", "enable_path": "/dev/null",
                "pwm_max": 255, "fan_max": 2000, "rpm": 1200,
            },
        }
        self.temps = {
            "k10temp:temp1": {"id": "k10temp:temp1", "name": "k10temp",
                              "label": "Tctl", "value": 55.0},
        }
        self.patches = [
            mock.patch.object(gui, "CONFIG_FILE", self.cfg_file),
            mock.patch.object(gui, "discover",
                              lambda *a, **k: (self.chans, self.temps)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def make_app(self):
        import tkinter as tk
        try:
            app = gui.FanHubGui()
            app.update()
        except tk.TclError as e:
            self.skipTest(f"Tk unavailable: {e}")
        self.addCleanup(self._destroy_app, app)
        return app

    @staticmethod
    def _destroy_app(app):
        job = getattr(app, "_save_job", None)
        if job is not None:
            try:
                app.after_cancel(job)
            except Exception:
                pass
        app.destroy()

    def test_channels_are_listed(self):
        app = self.make_app()
        self.assertEqual(list(app.chan_state), ["fake:pwm1"])

    def test_mode_switch_shows_hidden_controls(self):
        app = self.make_app()
        cs = app.chan_state["fake:pwm1"]
        cs["mode_var"].set("curve")
        app._mode_changed("fake:pwm1")
        self.assertTrue(cs["curve_frame"].winfo_manager())
        self.assertFalse(cs["manual_frame"].winfo_manager())
        cs["mode_var"].set("manual")
        app._mode_changed("fake:pwm1")
        self.assertFalse(cs["curve_frame"].winfo_manager())
        self.assertTrue(cs["manual_frame"].winfo_manager())
        cs["mode_var"].set("auto")
        app._mode_changed("fake:pwm1")
        self.assertFalse(cs["curve_frame"].winfo_manager())
        self.assertFalse(cs["manual_frame"].winfo_manager())

    def test_changes_are_saved_to_config(self):
        app = self.make_app()
        cs = app.chan_state["fake:pwm1"]
        cs["mode_var"].set("curve")
        app._mode_changed("fake:pwm1")
        cs["curve_vars"]["min_temp"].set(40)
        cs["curve_vars"]["max_temp"].set(75)
        app._apply()
        with open(self.cfg_file) as f:
            cfg = json.load(f)
        ch = cfg["channels"]["fake:pwm1"]
        self.assertEqual(ch["mode"], "curve")
        self.assertEqual(ch["curve"]["min_temp"], 40.0)
        self.assertEqual(ch["curve"]["max_temp"], 75.0)

    def test_rgb_toggle_switches_brightness_controls(self):
        app = self.make_app()
        app.var_rgb_enabled.set(True)
        app._apply_sync_visibility(save=False)
        self.assertTrue(app.sync_widgets[0].winfo_manager())
        self.assertFalse(app.fixed_slider.winfo_manager())
        self.assertTrue(app.srcrow.winfo_manager())
        app.var_rgb_enabled.set(False)
        app._apply_sync_visibility(save=False)
        self.assertFalse(app.sync_widgets[0].winfo_manager())
        self.assertTrue(app.fixed_slider.winfo_manager())
        self.assertFalse(app.srcrow.winfo_manager())

    def test_fixed_brightness_saved(self):
        app = self.make_app()
        app.var_rgb_enabled.set(False)
        app.vars["rgb_fixed_percent"].set(37.0)
        app._apply()
        with open(self.cfg_file) as f:
            cfg = json.load(f)
        self.assertFalse(cfg["rgb"]["enabled"])
        self.assertEqual(cfg["rgb"]["fixed_percent"], 37.0)


if __name__ == "__main__":
    unittest.main()
