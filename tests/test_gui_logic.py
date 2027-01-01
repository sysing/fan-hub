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
