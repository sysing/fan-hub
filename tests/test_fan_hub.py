#!/usr/bin/env python3
"""Tests for the Fan Hub daemon core (fan-hub.py)."""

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


hub = load_module("fan_hub", "fan-hub.py")


# ---------------- fake sysfs helpers ----------------
def write(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(str(value))


def make_hwmon(root):
    """Build a fake /sys/class/hwmon tree mirroring the real machine."""
    # motherboard Super-I/O: fan1/fan2 spinning, fan3 unused
    mb = os.path.join(root, "hwmon0")
    write(os.path.join(mb, "name"), "nct6792")
    for i in (1, 2):
        write(os.path.join(mb, f"fan{i}_input"), 900 + i)
        write(os.path.join(mb, f"pwm{i}"), 100)
        write(os.path.join(mb, f"pwm{i}_enable"), 5)
        write(os.path.join(mb, f"pwm{i}_max"), 255)
    write(os.path.join(mb, "fan3_input"), 0)
    write(os.path.join(mb, "pwm3"), 127)
    write(os.path.join(mb, "pwm3_enable"), 5)
    write(os.path.join(mb, "temp1_input"), 50500)
    write(os.path.join(mb, "temp1_label"), "CPUTIN")
    write(os.path.join(mb, "temp2_input"), 160000)  # out-of-range -> skipped
    write(os.path.join(mb, "temp2_label"), "AUXTIN")

    # GPU: amdgpu fan + temps
    gpu = os.path.join(root, "hwmon1")
    write(os.path.join(gpu, "name"), "amdgpu")
    write(os.path.join(gpu, "fan1_input"), 800)
    write(os.path.join(gpu, "fan1_max"), 3300)
    write(os.path.join(gpu, "pwm1"), 90)
    write(os.path.join(gpu, "pwm1_enable"), 2)
    write(os.path.join(gpu, "pwm1_max"), 255)
    write(os.path.join(gpu, "temp1_input"), 61000)
    write(os.path.join(gpu, "temp1_label"), "edge")

    # CPU temp sensor (read-only hwmon, no fans)
    cpu = os.path.join(root, "hwmon2")
    write(os.path.join(cpu, "name"), "k10temp")
    write(os.path.join(cpu, "temp1_input"), 62500)
    write(os.path.join(cpu, "temp1_label"), "Tctl")


class DiscoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        make_hwmon(self.tmp.name)
        self.chans, self.temps = hub.discover(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_finds_active_controllable_channels(self):
        self.assertEqual(set(self.chans), {"nct6792:pwm1", "nct6792:pwm2",
                                           "amdgpu:pwm1"})

    def test_skips_zero_rpm_motherboard_header(self):
        self.assertNotIn("nct6792:pwm3", self.chans)

    def test_channel_fields(self):
        ch = self.chans["amdgpu:pwm1"]
        self.assertEqual(ch["pwm_max"], 255)
        self.assertEqual(ch["fan_max"], 3300)
        self.assertEqual(ch["rpm"], 800)
        self.assertTrue(ch["enable_path"].endswith("pwm1_enable"))
        mb = self.chans["nct6792:pwm1"]
        self.assertEqual(mb["rpm"], 901)

    def test_temperatures_and_bogus_filtering(self):
        self.assertIn("nct6792:temp1", self.temps)
        self.assertEqual(self.temps["nct6792:temp1"]["value"], 50.5)
        self.assertNotIn("nct6792:temp2", self.temps)  # 160°C out-of-range skipped
        self.assertEqual(self.temps["k10temp:temp1"]["label"], "Tctl")
        self.assertEqual(self.temps["amdgpu:temp1"]["value"], 61.0)

    def test_empty_root(self):
        empty = tempfile.TemporaryDirectory()
        try:
            self.assertEqual(hub.discover(empty.name), ({}, {}))
        finally:
            empty.cleanup()


class ColorAndCurveTests(unittest.TestCase):
    def base_rgb(self, **kw):
        rgb = json.loads(json.dumps(hub.DEFAULT_RGB))
        rgb.update(kw)
        return rgb

    def test_parse_hex(self):
        self.assertEqual(hub.parse_hex("#FF6600"), (255, 102, 0))
        self.assertEqual(hub.parse_hex("00ff00"), (0, 255, 0))
        self.assertEqual(hub.parse_hex("bogus", "#010203"), (1, 2, 3))

    def test_scaled_color(self):
        self.assertEqual(hub.scaled_color("#FFFFFF", 100), "FFFFFF")
        self.assertEqual(hub.scaled_color("#FFFFFF", 0), "000000")
        self.assertEqual(hub.scaled_color("#FF6600", 50), "803300")
        self.assertEqual(hub.scaled_color("#FFFFFF", 150), "FFFFFF")
        self.assertEqual(hub.scaled_color("#FFFFFF", -10), "000000")

    def test_percent_for_rpm_linear(self):
        rgb = self.base_rgb(min_percent=10, max_percent=100,
                            min_rpm=0, max_rpm=3300)
        self.assertAlmostEqual(hub.percent_for_rpm(0, rgb), 10)
        self.assertAlmostEqual(hub.percent_for_rpm(1650, rgb), 55)
        self.assertAlmostEqual(hub.percent_for_rpm(3300, rgb), 100)
        self.assertAlmostEqual(hub.percent_for_rpm(4000, rgb), 100)
        self.assertAlmostEqual(hub.percent_for_rpm(None, rgb), 10)

    def test_sync_mode_quantises_to_step(self):
        rgb = self.base_rgb(enabled=True, min_percent=10, max_percent=100,
                            min_rpm=0, max_rpm=3300, min_change=4,
                            base_color="#FFFFFF")
        # note: Python's round() is banker's rounding -> 10% / 4 = 2.5 -> 8%
        rpms = {0: 8.0, 1650: 56.0, 3300: 100.0}
        for rpm, expected_pct in rpms.items():
            pct, color = hub.rgb_target(rgb, rpm)
            self.assertEqual(pct, expected_pct, rpm)
            self.assertEqual(color, hub.scaled_color("#FFFFFF", pct))

    def test_fixed_mode_used_when_sync_off(self):
        rgb = self.base_rgb(enabled=False, fixed_percent=50,
                            base_color="#FF6600")
        self.assertEqual(hub.rgb_target(rgb, 9999), (50.0, "803300"))

    def test_fixed_zero_is_black(self):
        rgb = self.base_rgb(enabled=False, fixed_percent=0)
        pct, color = hub.rgb_target(rgb, 1000)
        self.assertEqual(pct, 0.0)
        self.assertEqual(color, "000000")

    def test_override_beats_everything(self):
        rgb = self.base_rgb(enabled=False, fixed_percent=0, override=True,
                            override_color="#FF0000")
        self.assertEqual(hub.rgb_target(rgb, 0), (100.0, "FF0000"))
        rgb = self.base_rgb(enabled=True, override=True,
                            override_color="#00ff00")
        self.assertEqual(hub.rgb_target(rgb, 3300), (100.0, "00FF00"))

    def test_rpm_curve_has_no_effect_when_sync_off(self):
        a = hub.rgb_target(self.base_rgb(enabled=False, fixed_percent=40), 0)
        b = hub.rgb_target(self.base_rgb(enabled=False, fixed_percent=40), 3300)
        self.assertEqual(a, b)


class ApplyRgbTests(unittest.TestCase):
    def test_zero_uses_off_mode(self):
        with mock.patch.object(hub.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            self.assertTrue(hub.apply_rgb("000000", "Static"))
            args = run.call_args[0][0]
        self.assertIn("Off", args)
        self.assertNotIn("Static", args)

    def test_normal_colour_keeps_mode(self):
        with mock.patch.object(hub.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            self.assertTrue(hub.apply_rgb("FF6600", "Static"))
            args = run.call_args[0][0]
        self.assertIn("Static", args)
        self.assertIn("FF6600", args)

    def test_failure_returns_false(self):
        with mock.patch.object(hub.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=1)
            self.assertFalse(hub.apply_rgb("FFFFFF", "Static"))


class ConfigTests(unittest.TestCase):
    def test_defaults_present(self):
        cfg = hub.normalise_config({})
        self.assertEqual(cfg["poll_interval"], hub.DEFAULT_POLL)
        self.assertIn("rgb", cfg)
        self.assertEqual(cfg["rgb"]["fixed_percent"], 100.0)
        self.assertEqual(set(cfg["channels"]), set(hub.DEFAULT_CHANNELS))

    def test_clamps_out_of_range_values(self):
        cfg = hub.normalise_config({
            "poll_interval": 999,
            "rgb": {"min_percent": -5, "max_percent": 500,
                    "fixed_percent": 250, "min_change": -1},
            "channels": {"nct6792:pwm1": {
                "mode": "bogus", "manual_percent": 150, "min_percent": -3,
                "curve": {"min_temp": 999, "max_temp": -999,
                          "min_percent": 500, "max_percent": -1},
            }},
        })
        self.assertEqual(cfg["poll_interval"], 30.0)
        self.assertEqual(cfg["rgb"]["min_percent"], 0)
        self.assertEqual(cfg["rgb"]["max_percent"], 100)
        self.assertEqual(cfg["rgb"]["fixed_percent"], 100)
        self.assertEqual(cfg["rgb"]["min_change"], 0)
        ch = cfg["channels"]["nct6792:pwm1"]
        self.assertEqual(ch["mode"], "auto")
        self.assertEqual(ch["manual_percent"], 100)
        self.assertEqual(ch["min_percent"], 0)
        self.assertEqual(ch["curve"]["min_temp"], 150)
        self.assertEqual(ch["curve"]["max_temp"], -20)
        self.assertEqual(ch["curve"]["min_percent"], 100)
        self.assertEqual(ch["curve"]["max_percent"], 0)

    def test_partial_channel_merge_keeps_defaults(self):
        cfg = hub.normalise_config({
            "channels": {"nct6792:pwm1": {"mode": "manual",
                                          "curve": {"max_temp": 70}}},
        })
        ch = cfg["channels"]["nct6792:pwm1"]
        self.assertEqual(ch["mode"], "manual")
        self.assertEqual(ch["curve"]["max_temp"], 70)
        self.assertEqual(ch["curve"]["min_temp"], 45.0)  # default kept
        self.assertEqual(ch["label"], "CPU fan")

    def test_unknown_channel_id_gets_template(self):
        cfg = hub.normalise_config({
            "channels": {"foo:pwm9": {"mode": "curve"}},
        })
        ch = cfg["channels"]["foo:pwm9"]
        self.assertEqual(ch["mode"], "curve")
        self.assertIn("curve", ch)


class FanControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "hwmon")
        make_hwmon(self.root)
        self.orig_file = os.path.join(self.tmp.name, "originals.json")
        self.patcher = mock.patch.object(hub, "ORIG_FILE", self.orig_file)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.chans, self.temps = hub.discover(self.root)
        self.ctrl = hub.FanController()

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def read(self, *parts):
        with open(self.path(*parts)) as f:
            return f.read().strip()

    def test_auto_mode_touches_nothing(self):
        ch = self.chans["nct6792:pwm1"]
        self.ctrl.apply(ch, {"mode": "auto"}, self.temps)
        self.assertEqual(self.read("hwmon0", "pwm1_enable"), "5")
        self.assertEqual(self.read("hwmon0", "pwm1"), "100")
        self.assertEqual(self.ctrl.originals, {})

    def test_manual_takes_control(self):
        ch = self.chans["nct6792:pwm1"]
        self.ctrl.apply(ch, {"mode": "manual", "manual_percent": 65}, self.temps)
        self.assertEqual(self.read("hwmon0", "pwm1_enable"), "1")
        self.assertEqual(self.read("hwmon0", "pwm1"), str(round(0.65 * 255)))
        self.assertEqual(self.ctrl.originals, {"nct6792:pwm1": 5})
        with open(self.orig_file) as f:
            self.assertEqual(json.load(f), {"nct6792:pwm1": 5})

    def test_gpu_original_enable_captured(self):
        ch = self.chans["amdgpu:pwm1"]
        self.ctrl.apply(ch, {"mode": "manual", "manual_percent": 40}, self.temps)
        self.assertEqual(self.read("hwmon1", "pwm1_enable"), "1")
        self.assertEqual(self.ctrl.originals["amdgpu:pwm1"], 2)

    def test_curve_maps_temperature(self):
        ch = self.chans["nct6792:pwm1"]
        temps = dict(self.temps)
        temps["fake:temp"] = {"value": 50.0, "label": "T", "name": "fake", "id": "fake:temp"}
        cfg = {"mode": "curve", "min_percent": 20, "curve": {
            "temp": "fake:temp", "min_temp": 30.0, "max_temp": 70.0,
            "min_percent": 30.0, "max_percent": 100.0}}
        self.ctrl.apply(ch, cfg, temps)
        self.assertEqual(self.read("hwmon0", "pwm1_enable"), "1")
        # 50C halfway between 30-70 -> 65%
        self.assertEqual(self.read("hwmon0", "pwm1"), str(round(0.65 * 255)))

    def test_curve_clamps_to_safety_floor(self):
        ch = self.chans["nct6792:pwm1"]
        temps = {"fake:temp": {"value": 0.0, "label": "T", "name": "fake", "id": "fake:temp"}}
        cfg = {"mode": "curve", "min_percent": 0, "curve": {
            "temp": "fake:temp", "min_temp": 30.0, "max_temp": 70.0,
            "min_percent": 0.0, "max_percent": 100.0}}
        self.ctrl.apply(ch, cfg, temps)
        # below curve -> 0%, but floor is max(20, channel min_percent=0) = 20%
        self.assertEqual(self.read("hwmon0", "pwm1"), str(round(0.20 * 255)))

    def test_manual_clamps_to_floor(self):
        ch = self.chans["nct6792:pwm1"]
        self.ctrl.apply(ch, {"mode": "manual", "manual_percent": 0,
                             "min_percent": 0}, self.temps)
        self.assertEqual(self.read("hwmon0", "pwm1"), str(round(0.20 * 255)))

    def test_missing_temp_source_skips(self):
        ch = self.chans["nct6792:pwm1"]
        cfg = {"mode": "curve", "min_percent": 25, "curve": {
            "temp": "nope:temp1", "min_temp": 30, "max_temp": 70,
            "min_percent": 30, "max_percent": 100}}
        self.ctrl.apply(ch, cfg, self.temps)
        self.assertEqual(self.read("hwmon0", "pwm1_enable"), "5")
        self.assertEqual(self.read("hwmon0", "pwm1"), "100")
        self.assertEqual(self.ctrl.originals, {})

    def test_switching_back_to_auto_restores_hardware_mode(self):
        ch = self.chans["nct6792:pwm1"]
        self.ctrl.apply(ch, {"mode": "manual", "manual_percent": 70}, self.temps)
        self.ctrl.apply(ch, {"mode": "auto"}, self.temps)
        self.assertEqual(self.read("hwmon0", "pwm1_enable"), "5")
        self.assertTrue(all(v == "5" for v in [self.read("hwmon0", "pwm1_enable")]))
        self.assertEqual(self.ctrl.originals, {})
        self.assertFalse(os.path.exists(self.orig_file))

    def test_restore_all_on_shutdown(self):
        self.ctrl.apply(self.chans["nct6792:pwm1"],
                        {"mode": "manual", "manual_percent": 60}, self.temps)
        self.ctrl.apply(self.chans["amdgpu:pwm1"],
                        {"mode": "manual", "manual_percent": 60}, self.temps)
        self.ctrl.restore_all(self.chans)
        self.assertEqual(self.read("hwmon0", "pwm1_enable"), "5")
        self.assertEqual(self.read("hwmon1", "pwm1_enable"), "2")
        self.assertFalse(os.path.exists(self.orig_file))

    def test_state_file_recovers_originals_after_restart(self):
        ch = self.chans["nct6792:pwm1"]
        self.ctrl.apply(ch, {"mode": "manual", "manual_percent": 70}, self.temps)
        # simulate unclean restart: new controller reads persisted originals
        ctrl2 = hub.FanController()
        self.assertEqual(ctrl2.originals, {"nct6792:pwm1": 5})
        ctrl2.apply(ch, {"mode": "auto"}, self.temps)
        self.assertEqual(self.read("hwmon0", "pwm1_enable"), "5")
        self.assertEqual(ctrl2.originals, {})

    def test_restore_ignores_vanished_hardware(self):
        self.ctrl.originals = {"ghost:pwm1": 5}
        self.ctrl._save_originals()
        self.ctrl.restore_all(self.chans)
        self.assertEqual(self.ctrl.originals, {})
        self.assertFalse(os.path.exists(self.orig_file))


class ServerTests(unittest.TestCase):
    def test_reuses_listening_server_without_spawning(self):
        srv = hub.OpenRGBServer()
        with mock.patch.object(srv, "port_open", return_value=True), \
                mock.patch.object(srv, "start") as start:
            self.assertTrue(srv.ensure())
            start.assert_not_called()

    def test_spawns_when_port_closed(self):
        srv = hub.OpenRGBServer()
        with mock.patch.object(srv, "port_open", side_effect=[False, True]), \
                mock.patch.object(srv, "start") as start:
            self.assertTrue(srv.ensure())
            start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
