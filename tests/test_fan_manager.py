import contextlib
import importlib.util
import io
import json
import logging
import os
import tempfile
import textwrap
import time
import unittest
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "fan_manager", os.path.join(os.path.dirname(__file__), "..", "fan-manager.py"))
fm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fm)
fm.log.addHandler(logging.NullHandler())   # keep test output quiet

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


def pi_settings(**overrides):
    s = SimpleNamespace(target_temp=55, buffer=1, kp=5, ki=0.08, smoothing=0,
                        min_fan_speed=15, poll_interval=2)
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


class PIControllerTest(unittest.TestCase):
    def run_pi(self, pi, temps, speed):
        """Feed temps, sending each output back as the current speed (as the loop does)."""
        outputs = []
        for temp in temps:
            speed = pi.update(temp, speed)
            outputs.append(speed)
        return outputs

    def test_in_buffer_holds_speed(self):
        pi = fm.PIController(pi_settings())
        self.assertEqual(self.run_pi(pi, [54, 55, 56, 55], 40), [40, 40, 40, 40])

    def test_proportional_and_integral(self):
        pi = fm.PIController(pi_settings())
        # 3 degrees outside the band: P adds 15 at once, I adds 0.48 per poll (0.08*3*2)
        self.assertEqual(self.run_pi(pi, [59], 40), [55])
        outputs = self.run_pi(pi, [59] * 10, 55)
        self.assertEqual(outputs[-1], 60)
        self.assertEqual(outputs, sorted(outputs))   # rises steadily, no jumps back

    def test_integral_holds_after_returning_to_band(self):
        pi = fm.PIController(pi_settings())
        self.run_pi(pi, [59] * 20, 40)
        held = pi.update(55, 0)
        # back in band: the P part drops away, the speed the integral built up stays
        self.assertGreater(held, 40)
        self.assertEqual(self.run_pi(pi, [55] * 5, held), [held] * 5)

    def test_cooling_lowers_speed(self):
        pi = fm.PIController(pi_settings())
        outputs = self.run_pi(pi, [50] * 10, 60)
        self.assertLess(outputs[-1], 40)
        self.assertEqual(outputs, sorted(outputs, reverse=True))

    def test_clamped_to_limits(self):
        pi = fm.PIController(pi_settings())
        self.assertEqual(self.run_pi(pi, [80] * 3, 90)[-1], 100)
        pi = fm.PIController(pi_settings())
        self.assertEqual(self.run_pi(pi, [30] * 3, 20)[-1], 15)

    def test_anti_windup(self):
        pi = fm.PIController(pi_settings())
        self.run_pi(pi, [80] * 500, 90)               # pinned at 100% for a long time
        self.assertLessEqual(pi.integral, 100)
        # once it cools to just below the band the speed drops right away, not after
        # unwinding a huge integral
        self.assertLess(pi.update(53, 100), 100)

    def test_reset_starts_from_actual_speed(self):
        pi = fm.PIController(pi_settings())
        self.run_pi(pi, [59] * 20, 40)
        pi.reset()
        # e.g. resuming at 100% after a cutoff: continue from 100, not the old integral
        self.assertEqual(pi.update(55, 100), 100)
        self.assertEqual(pi.integral, 100)

    def test_failed_command_does_not_reset(self):
        pi = fm.PIController(pi_settings())
        pi.update(59, 40)
        integral = pi.integral
        pi.update(55, 40)          # speed command failed, so fans still report 40
        self.assertEqual(pi.integral, integral)

    def test_smoothing(self):
        pi = fm.PIController(pi_settings(smoothing=8))    # alpha = 2 / (8 + 2) = 0.2
        pi.update(55, 40)
        pi.update(65, 40)
        self.assertAlmostEqual(pi.smoothed, 57.0)
        raw = fm.PIController(pi_settings())
        raw.update(55, 40)
        raw.update(65, 40)
        self.assertEqual(raw.smoothed, 65.0)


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

    def test_pi_settings(self):
        s = fm.load_settings(self.config({"ShiftBy = distance": "ShiftBy = pi"}))
        self.assertEqual((s.shift_by, s.kp, s.ki, s.smoothing), ("pi", 5.0, 0.08, 10.0))
        s = fm.load_settings(self.config({"ShiftBy = distance": "ShiftBy = PI\nKp = 2.5\nKi = 0"}))
        self.assertEqual((s.kp, s.ki), (2.5, 0.0))
        for extra in ("Kp = 0\nKi = 0", "Kp = -1", "Ki = fast", "Smoothing = nan", "Kp = inf"):
            with self.subTest(extra=extra):
                with self.assertRaises(fm.ConfigError):
                    fm.load_settings(self.config({"ShiftBy = distance": "ShiftBy = pi\n" + extra}))

    def test_default_config_uses_pi(self):
        path = os.path.join(os.path.dirname(__file__), "..", "conf.d", "default.conf")
        s = fm.load_settings(path)
        self.assertEqual((s.shift_by, s.kp, s.ki, s.smoothing), ("pi", 5.0, 0.08, 10.0))

    def test_monitoring_settings(self):
        s = fm.load_settings(self.config())
        self.assertEqual((s.status_file, s.prometheus_file), (fm.DEFAULT_STATUS_FILE, ""))
        for section in ("PrometheusFile = relative/x.prom", "PrometheusFile = /tmp/x.txt",
                        "StatusFile = status.json"):
            with self.subTest(section=section):
                with self.assertRaises(fm.ConfigError):
                    fm.load_settings(self.config(append="\n[Monitoring]\n" + section + "\n"))
        s = fm.load_settings(self.config(append="\n[Monitoring]\nStatusFile =\n"))
        self.assertEqual(s.status_file, "")

    def test_keeping_zero_log_files_rejected(self):
        # Python's rotating handler never rotates with 0 backups, so the log would grow forever
        with self.assertRaises(fm.ConfigError):
            fm.load_settings(self.config({"LogFilesToKeep = 5": "LogFilesToKeep = 0"}))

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

    def test_take_control_forgets_stale_speed(self):
        # A failed release, then enable succeeds but the speed command fails: the old
        # speed must not be trusted, or the next apply() of that speed sends nothing.
        self.controller.take_control(40)
        self.fail.add(fm.IPMI_ENABLE_AUTO[-1])
        self.controller.release()
        self.fail = {"0x28"}
        self.controller.apply(40)
        self.assertEqual((self.controller.manual, self.controller.speed), (True, None))
        self.fail = set()
        self.calls.clear()
        self.controller.apply(40)
        self.assertEqual(self.calls, ["0x28"])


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


class FakeIpmi:
    """Records fan commands as readable strings: 'manual', 'auto' or a speed number."""

    def __init__(self):
        self.calls = []
        self.fail_speeds = False

    def __call__(self, cmd):
        if cmd == fm.IPMI_ENABLE_MANUAL:
            self.calls.append("manual")
        elif cmd == fm.IPMI_ENABLE_AUTO:
            self.calls.append("auto")
        else:
            self.calls.append(int(cmd[-1], 16))
            return not self.fail_speeds
        return True

    def take(self):
        calls, self.calls = self.calls, []
        return calls


def loop_settings(**overrides):
    s = SimpleNamespace(
        temp_calculation="Max", high_temp_cutoff=65, cutoff_hysteresis=5,
        min_fan_speed=15, startup_speed=30, poll_interval=2, recent_time=3600,
        control_type="TargetTempWithBuffer", target_temp=55, buffer=1, shift_by="distance",
        collect_stats=False, status_file="", prometheus_file="")
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


class FanManagerLoopTest(unittest.TestCase):
    def make(self, **overrides):
        self.ipmi = FakeIpmi()
        self.controller = fm.FanController(self.ipmi)
        self.temps = []
        self.source = "coretemp: 2 CPU(s), 24 core sensor(s)"

        def read_temp():
            value = self.temps.pop(0)
            if isinstance(value, Exception):
                raise value
            return value, self.source
        self.manager = fm.FanManager(loop_settings(**overrides), self.controller, read_temp)
        self.manager.start()
        return self.manager

    def poll(self, *temps):
        """Run one poll per temp and return the fan commands sent."""
        self.temps.extend(temps)
        for _ in temps:
            self.manager.poll()
        return self.ipmi.take()

    def test_startup_takes_control_at_startup_speed(self):
        self.make()
        self.assertEqual(self.ipmi.take(), ["manual", 30])

    def test_target_temp_adjusts_speed(self):
        self.make()
        self.ipmi.take()
        self.assertEqual(self.poll(55), [])        # in buffer: nothing sent
        self.assertEqual(self.poll(59), [33])      # 3 above the band
        self.assertEqual(self.poll(50), [29])      # 4 below the band
        self.assertEqual(self.manager.daily.value, 54.67)

    def test_pi_mode_in_loop(self):
        self.make(shift_by="pi", kp=5, ki=0.08, smoothing=0)
        self.ipmi.take()
        self.assertEqual(self.poll(55), [])        # in band: holds startup speed
        self.assertEqual(self.poll(59), [45])      # P: 3 degrees * 5 = +15
        self.assertEqual(self.poll(55), [30])      # back in band: P part gone, small I gain kept
        self.assertGreater(self.manager.pi.integral, 30)

    def test_pi_resumes_from_100_after_cutoff(self):
        self.make(shift_by="pi", kp=5, ki=0.08, smoothing=0)
        self.ipmi.take()
        self.poll(66)
        self.assertEqual(self.poll(60), ["manual", 100])
        commands = self.poll(*[52] * 20)
        self.assertEqual(commands, sorted(commands, reverse=True))   # steady ramp down
        self.assertLess(self.controller.speed, 90)

    def test_temp_map_follows_curve(self):
        self.make(control_type="TempMap", temp_map={40: 20, 50: 40, 60: 80})
        self.ipmi.take()
        self.assertEqual(self.poll(45, 45, 52), [20, 40])

    def test_cutoff_releases_once_and_resumes_with_hysteresis(self):
        self.make()
        self.ipmi.take()
        self.assertEqual(self.poll(66), ["auto"])
        self.assertTrue(self.manager.in_cutoff)
        self.assertEqual(self.poll(64, 61, 66), [])  # still above resume point: no repeats
        self.assertEqual(self.poll(60), ["manual", 100])  # resume at 100% (still above band)
        self.assertEqual(self.poll(50), [96])             # then adjust down as normal
        self.assertFalse(self.manager.in_cutoff)

    def test_cutoff_at_exact_limit_does_not_trigger(self):
        self.make()
        self.ipmi.take()
        self.poll(65)
        self.assertFalse(self.manager.in_cutoff)

    def test_failed_release_retried(self):
        self.make()
        self.ipmi.take()
        original = self.ipmi.__call__
        self.controller._run = lambda cmd: False if cmd == fm.IPMI_ENABLE_AUTO else original(cmd)
        self.poll(70, 70)
        self.assertIsNone(self.controller.manual)
        self.controller._run = self.ipmi
        self.assertEqual(self.poll(70), ["auto"])
        self.assertFalse(self.controller.manual)

    def test_failed_speed_command_retried_next_poll(self):
        self.make()
        self.ipmi.take()
        self.ipmi.fail_speeds = True
        self.assertEqual(self.poll(59), [33])
        self.assertEqual(self.controller.speed, 30)
        self.ipmi.fail_speeds = False
        self.assertEqual(self.poll(59), [33])
        self.assertEqual(self.controller.speed, 33)

    def test_sensor_failure_hands_control_to_bmc_and_recovers(self):
        self.make()
        self.ipmi.take()
        self.assertEqual(self.poll(RuntimeError("gone"), RuntimeError("gone")), ["auto"])
        self.assertEqual(self.manager.sensor_failures, 2)
        self.assertEqual(self.poll(55), ["manual", 30])   # retake at startup-speed baseline
        self.assertEqual(self.manager.sensor_failures, 0)
        self.assertEqual(self.manager.daily.value, 55.0)  # failed reads not averaged

    def test_sensor_failure_limit_exits(self):
        self.make()
        self.temps.extend([RuntimeError("gone")] * fm.SENSOR_FAILURE_LIMIT)
        for _ in range(fm.SENSOR_FAILURE_LIMIT - 1):
            self.manager.poll()
        with self.assertRaises(RuntimeError):
            self.manager.poll()

    def test_stats_written(self):
        self.make(collect_stats=True)
        with self.assertLogs(fm.stats_log, "INFO") as logs:
            self.poll(55, 66)
        self.assertEqual([r.getMessage() for r in logs.records],
                         ["30,55,manual,,55,,", ",66,cutoff,,55,,"])


class MainTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.ipmi = FakeIpmi()
        self._patches = [(fm, "run_ipmi", fm.run_ipmi), (fm, "run", fm.run),
                         (fm.shutil, "which", fm.shutil.which)]
        fm.run_ipmi = self.ipmi
        fm.shutil.which = lambda name: "/usr/bin/" + name
        self.addCleanup(self._restore)

    def _restore(self):
        for obj, name, value in self._patches:
            setattr(obj, name, value)
        for logger in (fm.log, fm.stats_log):
            for handler in list(logger.handlers):
                if not isinstance(handler, logging.NullHandler):
                    logger.removeHandler(handler)
                    handler.close()

    def config(self, replace=None):
        text = BASE_CONFIG.format(tm=self.write("x.tm", "40,20\n"))
        text = text.replace("LogDirectory = /tmp", f"LogDirectory = {self.dir}/log")
        for old, new in (replace or {}).items():
            text = text.replace(old, new)
        return self.write("x.conf", text)

    def test_invalid_config_exits_1(self):
        path = self.config({"PollInterval = 2": "PollInterval = 0"})
        self.assertEqual(fm.main(["-C", path]), 1)
        self.assertEqual(self.ipmi.calls, [])

    def test_percent_in_config_is_literal(self):
        path = self.config({"LogName = fm.log": "LogName = fm-100%.log"})
        self.assertEqual(fm.load_settings(path).log_name, "fm-100%.log")

    def test_missing_ipmitool_exits_1(self):
        fm.shutil.which = lambda name: None
        self.assertEqual(fm.main(["-C", self.config()]), 1)

    def test_crash_exits_1_and_releases(self):
        def crash(settings, controller):
            controller.take_control(30)
            raise RuntimeError("boom")
        fm.run = crash
        self.assertEqual(fm.main(["-C", self.config()]), 1)
        self.assertEqual(self.ipmi.calls, ["manual", 30, "auto"])

    def test_sigterm_exit_releases(self):
        def stopped(settings, controller):
            controller.take_control(30)
            fm.handle_sigterm(None, None)
        fm.run = stopped
        with self.assertRaises(SystemExit) as cm:
            fm.main(["-C", self.config()])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(self.ipmi.calls, ["manual", 30, "auto"])
        with open(os.path.join(self.dir, "log", "fm.log")) as f:
            self.assertIn("Fan Manager stopped", f.read())


class SensorTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self._globs = (fm.HWMON_GLOB, fm.THERMAL_ZONE_GLOB)
        fm.HWMON_GLOB = os.path.join(self.dir, "hwmon", "hwmon*")
        fm.THERMAL_ZONE_GLOB = os.path.join(self.dir, "thermal", "thermal_zone*", "temp")
        self.addCleanup(self._restore)

    def _restore(self):
        fm.HWMON_GLOB, fm.THERMAL_ZONE_GLOB = self._globs

    def hwmon(self, index, name, sensors):
        """sensors: list of (label, millidegrees or None for unreadable)."""
        d = os.path.join(self.dir, "hwmon", f"hwmon{index}")
        os.makedirs(d)
        self.write(os.path.join(d, "name"), name + "\n")
        for n, (label, value) in enumerate(sensors, 1):
            if label:
                self.write(os.path.join(d, f"temp{n}_label"), label + "\n")
            self.write(os.path.join(d, f"temp{n}_input"),
                       "garbage" if value is None else f"{value}\n")

    def zone(self, index, value):
        d = os.path.join(self.dir, "thermal", f"thermal_zone{index}")
        os.makedirs(d)
        self.write(os.path.join(d, "temp"), f"{value}\n")

    def dual_xeon(self):
        self.hwmon(0, "coretemp", [("Package id 0", 70000), ("Core 0", 50000), ("Core 1", 60000)])
        self.hwmon(1, "coretemp", [("Package id 1", 66000), ("Core 0", 40000), ("Core 1", 45000)])
        self.hwmon(2, "acpitz", [("", 90000)])     # not a CPU driver: ignored

    def test_max_is_hottest_core_without_package(self):
        self.dual_xeon()
        self.assertEqual(fm.read_cpu_temp("Max"),
                         (60, "coretemp: 2 CPU(s), 4 core sensor(s)"))

    def test_avg_is_mean_of_each_cpus_hottest_core(self):
        self.dual_xeon()
        self.assertEqual(fm.read_cpu_temp("Avg")[0], 52)    # (60 + 45) / 2

    def test_amd_ignores_offset_tctl(self):
        self.hwmon(0, "k10temp", [("Tctl", 80000), ("Tdie", 60000), ("Tccd1", 58000)])
        self.assertEqual(fm.read_cpu_temp("Max")[0], 60)

    def test_unlabelled_sensors_all_used(self):
        self.hwmon(0, "coretemp", [("", 50000), ("", 55000)])
        self.assertEqual(fm.read_cpu_temp("Max")[0], 55)

    def test_unreadable_sensor_skipped(self):
        self.hwmon(0, "coretemp", [("Core 0", None), ("Core 1", 48000)])
        self.assertEqual(fm.read_cpu_temp("Max")[0], 48)

    def test_thermal_zone_fallback(self):
        self.zone(0, 40000)
        self.zone(12, 50000)                 # two-digit zones are found too
        self.assertEqual(fm.read_cpu_temp("Max"), (50, "thermal_zone: 2 zone(s)"))
        self.assertEqual(fm.read_cpu_temp("Avg")[0], 45)

    def test_no_sensors(self):
        with self.assertRaises(RuntimeError):
            fm.read_cpu_temp("Max")


class CsvHandlerTest(TempDirTest):
    def test_old_format_file_rotated_before_new_columns(self):
        path = self.write("stats.csv", "timestamp,fan_speed,temp\n2026-01-01 00:00:00,30,55\n")
        handler = fm.CsvRotatingFileHandler(path, maxBytes=10**6, backupCount=2,
                                            header=fm.STATS_HEADER)
        handler.close()
        with open(path) as f:
            self.assertEqual(f.read(), fm.STATS_HEADER + "\n")
        with open(path + ".1") as f:
            self.assertTrue(f.read().startswith("timestamp,fan_speed,temp\n2026"))

    def test_matching_file_appended(self):
        path = self.write("stats.csv", fm.STATS_HEADER + "\nrow\n")
        fm.CsvRotatingFileHandler(path, maxBytes=10**6, backupCount=2,
                                  header=fm.STATS_HEADER).close()
        self.assertFalse(os.path.exists(path + ".1"))

    def test_new_file_gets_header(self):
        path = os.path.join(self.dir, "new.csv")
        fm.CsvRotatingFileHandler(path, maxBytes=10**6, backupCount=2,
                                  header=fm.STATS_HEADER).close()
        with open(path) as f:
            self.assertEqual(f.read(), fm.STATS_HEADER + "\n")


class MonitoringTest(TempDirTest):
    def make(self, **overrides):
        overrides.setdefault("status_file", os.path.join(self.dir, "run", "status.json"))
        overrides.setdefault("prometheus_file", os.path.join(self.dir, "fan-manager.prom"))
        self.ipmi = FakeIpmi()
        self.temps = []
        self.source = "coretemp: 2 CPU(s), 24 core sensor(s)"
        self.manager = fm.FanManager(loop_settings(**overrides), fm.FanController(self.ipmi),
                                     lambda: (self.temps.pop(0), self.source))
        self.manager.start()

    def status(self):
        with open(self.manager.s.status_file) as f:
            return json.load(f)

    def test_status_file(self):
        self.make(shift_by="pi", kp=5, ki=0.08, smoothing=0)
        self.temps.append(59)
        self.manager.poll()
        st = self.status()
        self.assertEqual({k: st[k] for k in ("mode", "temp", "fan_speed", "smoothed", "target",
                                             "p_term", "sensors", "sensor_failures")},
                         {"mode": "manual", "temp": 59, "fan_speed": 45, "smoothed": 59.0,
                          "target": 55, "p_term": 15.0, "sensors": self.source,
                          "sensor_failures": 0})

    def test_status_during_sensor_failure_and_cutoff(self):
        self.make()
        self.temps.append(RuntimeError("gone"))
        self.manager.read_temp = lambda: (_ for _ in ()).throw(RuntimeError("gone"))
        self.manager.poll()
        self.assertEqual((self.status()["mode"], self.status()["temp"],
                          self.status()["fan_speed"]), ("sensor-failure", None, None))
        self.manager.read_temp = lambda: (70, self.source)
        self.manager.poll()
        self.assertEqual(self.status()["mode"], "cutoff")

    def test_prometheus_file(self):
        self.make()
        self.temps.append(57)
        self.manager.poll()
        with open(self.manager.s.prometheus_file) as f:
            text = f.read()
        self.assertIn("fan_manager_temperature_celsius 57\n", text)
        self.assertIn("fan_manager_fan_speed_percent 31\n", text)
        self.assertIn('fan_manager_mode{mode="manual"} 1\n', text)
        self.assertIn('fan_manager_mode{mode="cutoff"} 0\n', text)
        self.assertNotIn("pi_integral", text)                # not in pi mode: left out
        self.assertFalse(os.path.exists(self.manager.s.prometheus_file + ".tmp"))

    def test_disabled_outputs_write_nothing(self):
        self.make(status_file="", prometheus_file="")
        self.temps.append(55)
        self.manager.poll()
        self.assertEqual(os.listdir(self.dir), [])

    def test_write_error_logged_once(self):
        blocker = self.write("blocker", "")       # a file where a directory should be
        self.make(status_file=os.path.join(blocker, "status.json"), prometheus_file="")
        self.temps.extend([55, 55, 55])
        with self.assertLogs(fm.log, "ERROR") as logs:
            for _ in range(3):
                self.manager.poll()
        self.assertEqual(len(logs.records), 1)

    def test_sensor_change_logged(self):
        self.make()
        self.temps.extend([55, 55])
        with self.assertLogs(fm.log, "INFO") as logs:
            self.manager.poll()
            self.source = "thermal_zone: 3 zone(s)"
            self.manager.poll()
        messages = [r.getMessage() for r in logs.records]
        self.assertIn("Reading temperatures from coretemp: 2 CPU(s), 24 core sensor(s)", messages)
        self.assertIn("Temperature sensors changed: now thermal_zone: 3 zone(s) "
                      "(was coretemp: 2 CPU(s), 24 core sensor(s))", messages)

    def test_stats_row_in_pi_mode(self):
        self.make(shift_by="pi", kp=5, ki=0.08, smoothing=0, collect_stats=True,
                  status_file="", prometheus_file="")
        self.temps.append(59)
        with self.assertLogs(fm.stats_log, "INFO") as logs:
            self.manager.poll()
        self.assertEqual(logs.records[0].getMessage(), "45,59,manual,59.0,55,15.0,30.48")


class StatusCommandTest(TempDirTest):
    def config(self, status_file):
        text = BASE_CONFIG.format(tm=self.write("x.tm", "40,20\n"))
        text += f"\n[Monitoring]\nStatusFile = {status_file}\n"
        return self.write("x.conf", text)

    def status(self, *extra, updated_ago=1, **fields):
        path = os.path.join(self.dir, "status.json")
        updated = time.time() - updated_ago
        st = {"updated": updated, "started": updated - 7200, "pid": 42,
              "poll_interval": 2, "mode": "manual", "control_type": "TargetTempWithBuffer",
              "shift_by": "pi", "temp_calculation": "Max", "temp": 58, "smoothed": 57.6,
              "target": 60, "buffer": 2, "fan_speed": 34, "avg_24h": 52.1, "avg_recent": 55.3,
              "recent_window": "1hr", "high_temp_cutoff": 75, "resume_below": 70,
              "p_term": 0.0, "i_term": 34.2, "sensors": "coretemp: 2 CPU(s), 24 core sensor(s)",
              "sensor_failures": 0}
        st.update(fields)
        with open(path, "w") as f:
            json.dump(st, f)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fm.main(["--status", "-C", self.config(path), *extra])
        return code, out.getvalue()

    def test_running(self):
        code, out = self.status()
        self.assertEqual(code, 0)
        self.assertIn("Fan Manager: running, updated 1s ago", out)
        self.assertIn("58°C (Max), smoothed 57.6°C, target 60±2°C", out)
        self.assertIn("Fan speed:    34%", out)
        self.assertIn("PI terms:     P 0.0, I 34.2", out)
        self.assertIn("Uptime:       2h 0m (pid 42)", out)

    def test_stale(self):
        code, out = self.status(updated_ago=600)
        self.assertEqual(code, 1)
        self.assertIn("NOT UPDATING, last update 10m ago", out)

    def test_bmc_modes(self):
        code, out = self.status(mode="cutoff", fan_speed=None)
        self.assertIn("BMC control (above HighTempCutOff)", out)
        self.assertIn("Fan speed:    -", out)

    def test_json(self):
        code, out = self.status("--json")
        self.assertEqual((code, json.loads(out)["fan_speed"]), (0, 34))

    def test_not_running(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fm.main(["--status", "-C", self.config(os.path.join(self.dir, "none.json"))])
        self.assertEqual(code, 3)
        self.assertIn("not running", out.getvalue())


if __name__ == "__main__":
    unittest.main()
