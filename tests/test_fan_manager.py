import importlib.util
import os
import tempfile
import textwrap
import unittest
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "fan_manager", os.path.join(os.path.dirname(__file__), "..", "fan-manager.py"))
fm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fm)

BASE_CONFIG = """
[System]
TemperatureCalculation = Max
HighTempCutOff = 65
MinFanSpeed = 15
StartupSpeed = 30
PollInterval = 2
RecentTime = 3600
ControlType = TargetTempWithBuffer

[TargetTempWithBuffer]
TargetTemp = 55
Buffer = 1
ShiftBy = distance

[TempMap]
TempMapPath = {tm}

[Logging]
MaxLogSize = 5
LogFilesToKeep = 5
LogDirectory = /tmp
LogName = fm.log
CollectStats = false
"""


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.dir = self._dir.name

    def tearDown(self):
        self._dir.cleanup()

    def write(self, name, text):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write(textwrap.dedent(text))
        return path


class TargetTempSpeedTest(unittest.TestCase):
    def settings(self, shift_by="distance"):
        return SimpleNamespace(target_temp=55, buffer=1, shift_by=shift_by, min_fan_speed=15)

    def test_in_buffer_keeps_speed(self):
        for temp in (54, 55, 56):
            self.assertEqual(fm.target_temp_speed(temp, 40, self.settings()), 40)

    def test_distance_is_measured_from_buffer_edge(self):
        self.assertEqual(fm.target_temp_speed(59, 40, self.settings()), 43)
        self.assertEqual(fm.target_temp_speed(50, 40, self.settings()), 36)

    def test_shift_by_one(self):
        self.assertEqual(fm.target_temp_speed(64, 40, self.settings("one")), 41)
        self.assertEqual(fm.target_temp_speed(40, 40, self.settings("one")), 39)

    def test_clamped(self):
        self.assertEqual(fm.target_temp_speed(80, 95, self.settings()), 100)
        self.assertEqual(fm.target_temp_speed(30, 20, self.settings()), 15)


class TempMapTest(TempDirTest):
    settings = SimpleNamespace(min_fan_speed=10)
    temp_map = {40: 20, 50: 40, 60: 80}

    def test_lookup(self):
        self.assertEqual(fm.temp_map_speed(50, self.temp_map, self.settings), 40)
        self.assertEqual(fm.temp_map_speed(55, self.temp_map, self.settings), 40)  # nearest lower
        self.assertEqual(fm.temp_map_speed(30, self.temp_map, self.settings), 20)  # below map
        self.assertEqual(fm.temp_map_speed(61, self.temp_map, self.settings), 100)  # above map

    def test_min_speed_applied(self):
        self.assertEqual(fm.temp_map_speed(30, {30: 0}, self.settings), 10)

    def test_load(self):
        path = self.write("a.tm", "# comment\n40, 20\n\n50,40  # inline\n")
        self.assertEqual(fm.load_temp_map(path), {40: 20, 50: 40})

    def test_load_rejects_bad_lines(self):
        for text in ("40\n", "40,20,1\n", "x,20\n", "40,101\n", "# only comments\n"):
            with self.subTest(text=text):
                with self.assertRaises(fm.ConfigError):
                    fm.load_temp_map(self.write("bad.tm", text))

    def test_default_map_loads(self):
        path = os.path.join(os.path.dirname(__file__), "..", "conf.d", "default.tm")
        temp_map = fm.load_temp_map(path)
        self.assertEqual(temp_map[65], 100)


class SettingsTest(TempDirTest):
    def config(self, replace=None, append=""):
        tm = self.write("x.tm", "40,20\n")
        text = BASE_CONFIG.format(tm=tm)
        for old, new in (replace or {}).items():
            self.assertIn(old, text)
            text = text.replace(old, new)
        return self.write("x.conf", text + append)

    def test_valid(self):
        s = fm.load_settings(self.config())
        self.assertEqual(s.control_type, "TargetTempWithBuffer")
        self.assertEqual(s.cutoff_hysteresis, 5)  # fallback for older configs

    def test_overrides_and_case_insensitive(self):
        s = fm.load_settings(self.config({"ShiftBy = distance": "ShiftBy = ONE"}), "TempMap", "Avg")
        self.assertEqual((s.control_type, s.temp_calculation), ("TempMap", "Avg"))
        self.assertEqual(s.temp_map, {40: 20})
        s = fm.load_settings(self.config({"ShiftBy = distance": "ShiftBy = ONE"}))
        self.assertEqual(s.shift_by, "one")

    def test_invalid_values(self):
        cases = {
            "TemperatureCalculation = Max": "TemperatureCalculation = Median",
            "ControlType = TargetTempWithBuffer": "ControlType = Bogus",
            "PollInterval = 2": "PollInterval = 0",
            "ShiftBy = distance": "ShiftBy = lots",
            "StartupSpeed = 30": "StartupSpeed = 10",
            "MinFanSpeed = 15": "MinFanSpeed = abc",
            "TargetTemp = 55": "TargetTemp = 70",
            "CollectStats = false": "CollectStats = maybe",
        }
        for old, new in cases.items():
            with self.subTest(new=new):
                with self.assertRaises(fm.ConfigError):
                    fm.load_settings(self.config({old: new}))

    def test_missing_option(self):
        with self.assertRaises(fm.ConfigError):
            fm.load_settings(self.config({"HighTempCutOff = 65": ""}))

    def test_missing_file(self):
        with self.assertRaises(fm.ConfigError):
            fm.load_settings(os.path.join(self.dir, "nope.conf"))


class FanControllerTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.fail = set()

        def run(cmd):
            self.calls.append(cmd[-1] if cmd[:6] == fm.IPMI_SET_SPEED else tuple(cmd))
            return cmd[-1] not in self.fail
        self.controller = fm.FanController(run)

    def test_take_control_always_sends_speed(self):
        self.controller.take_control(30)
        self.assertEqual(self.calls, [tuple(fm.IPMI_ENABLE_MANUAL), "0x1e"])
        self.assertEqual((self.controller.manual, self.controller.speed), (True, 30))

    def test_apply_only_sends_changes(self):
        self.controller.take_control(30)
        self.calls.clear()
        self.controller.apply(30)
        self.assertEqual(self.calls, [])
        self.controller.apply(40)
        self.assertEqual(self.calls, ["0x28"])

    def test_apply_retakes_control_after_release(self):
        self.controller.take_control(30)
        self.controller.release()
        self.assertIsNone(self.controller.speed)
        self.calls.clear()
        self.controller.apply(30)
        self.assertEqual(self.calls, [tuple(fm.IPMI_ENABLE_MANUAL), "0x1e"])

    def test_failed_set_keeps_old_speed(self):
        self.controller.take_control(30)
        self.fail.add("0x28")
        self.assertFalse(self.controller.apply(40))
        self.assertEqual(self.controller.speed, 30)

    def test_failed_release_state_unknown(self):
        self.fail.add(fm.IPMI_ENABLE_AUTO[-1])
        self.assertFalse(self.controller.release())
        self.assertIsNone(self.controller.manual)


class RollingAverageTest(unittest.TestCase):
    def test_window(self):
        avg = fm.RollingAverage(3)
        self.assertEqual(avg.value, 0.0)
        for v in (10, 20, 30, 40):
            avg.add(v)
        self.assertEqual(avg.value, 30.0)


class FormatDurationTest(unittest.TestCase):
    def test_format(self):
        self.assertEqual(fm.format_duration(3600), "1hr")
        self.assertEqual(fm.format_duration(1800), "30min")
        self.assertEqual(fm.format_duration(45), "45s")


if __name__ == "__main__":
    unittest.main()
