#!/usr/bin/python3
"""Fan Manager for Dell PowerEdge servers.

Reads CPU temperatures and drives the chassis fans through ipmitool raw
commands, either holding a target temperature or following a fan curve.
Control is handed back to the BMC on exit and above HighTempCutOff.
"""

import argparse
import configparser
import glob
import json
import logging
import logging.handlers
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections import deque
from types import SimpleNamespace

IPMI_ENABLE_MANUAL = ["ipmitool", "raw", "0x30", "0x30", "0x01", "0x00"]
IPMI_ENABLE_AUTO = ["ipmitool", "raw", "0x30", "0x30", "0x01", "0x01"]
IPMI_SET_SPEED = ["ipmitool", "raw", "0x30", "0x30", "0x02", "0xff"]
IPMI_TIMEOUT = 10           # seconds before an ipmitool call is abandoned
WATCHDOG_PING_EVERY = 5     # seconds between systemd watchdog pings while sleeping
SENSOR_FAILURE_LIMIT = 10   # failed temperature reads in a row before giving up and exiting

CPU_HWMON_NAMES = ("coretemp", "k10temp", "zenpower")
HWMON_GLOB = "/sys/class/hwmon/hwmon*"
THERMAL_ZONE_GLOB = "/sys/class/thermal/thermal_zone*/temp"
DEFAULT_STATUS_FILE = "/run/fan-manager/status.json"
CONTROL_TYPES = ("TargetTempWithBuffer", "TempMap")
TEMP_CALCULATIONS = ("Max", "Avg")
SHIFT_BY = ("pi", "distance", "one")

log = logging.getLogger("fan-manager")
stats_log = logging.getLogger("fan-manager.stats")


class ConfigError(Exception):
    pass


# --------------------------------------------------------------------------
# systemd integration
# --------------------------------------------------------------------------

def sd_notify(message):
    """Send a notification to systemd (Type=notify / WatchdogSec). No-op outside systemd."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
    except OSError:
        pass


def sleep_with_watchdog(seconds):
    """Sleep, pinging the systemd watchdog regularly so long poll intervals are safe."""
    end = time.monotonic() + seconds
    while True:
        sd_notify("WATCHDOG=1")
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, WATCHDOG_PING_EVERY))


def handle_sigterm(signum, frame):
    # Turn SIGTERM (systemctl stop, shutdown) into a normal exit so the
    # finally block in main() hands fan control back to the BMC.
    sys.exit(0)


# --------------------------------------------------------------------------
# IPMI fan control
# --------------------------------------------------------------------------

def run_ipmi(cmd):
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=IPMI_TIMEOUT)
    except subprocess.TimeoutExpired:
        log.error("ipmitool timed out after %ss: %s", IPMI_TIMEOUT, " ".join(cmd))
        return False
    except OSError as e:
        log.error("Failed to run ipmitool: %s - %s", " ".join(cmd), e)
        return False
    if result.returncode != 0:
        log.error("ipmitool command failed (%s): %s - %s",
                  result.returncode, " ".join(cmd), result.stderr.strip())
        return False
    return True


class FanController:
    """Tracks what the BMC has actually been told. None means unknown."""

    def __init__(self, run=None):
        self._run = run or run_ipmi
        self.manual = None
        self.speed = None

    def set_speed(self, speed):
        if self._run(IPMI_SET_SPEED + [hex(speed)]):
            self.speed = speed
            return True
        return False

    def take_control(self, speed):
        """Switch to manual control and always send a speed, so state is known."""
        self.speed = None   # unknown until the speed command succeeds
        if not self._run(IPMI_ENABLE_MANUAL):
            self.manual = None
            return False
        self.manual = True
        return self.set_speed(speed)

    def release(self):
        """Hand fan control back to the BMC."""
        if self._run(IPMI_ENABLE_AUTO):
            self.manual = False
            self.speed = None
            return True
        self.manual = None
        self.speed = None
        return False

    def apply(self, speed):
        """Make sure manual control is on and the fans are at `speed`."""
        if self.manual is not True:
            return self.take_control(speed)
        if speed != self.speed:
            return self.set_speed(speed)
        return True


# --------------------------------------------------------------------------
# Temperature reading
# --------------------------------------------------------------------------

def _read_millidegrees(path):
    try:
        with open(path) as f:
            value = int(f.read().strip())
    except (OSError, ValueError):
        return None
    # Discard unsupported/broken sensors (0 or absurd values)
    if value <= 0 or value >= 150000:
        return None
    return value


def _read_label(input_path):
    try:
        with open(input_path[:-len("_input")] + "_label") as f:
            return f.read().strip()
    except OSError:
        return ""


def _core_inputs(inputs):
    """Pick a CPU's per-core sensors. Package sensors (Intel "Package id N") and AMD's Tctl
    (which can be offset 10-20C above the real temperature) are left out when per-core or
    per-die readings exist."""
    labelled = [(path, _read_label(path)) for path in inputs]
    cores = [path for path, label in labelled
             if label.startswith(("Core", "Tccd")) or label == "Tdie"]
    return cores or inputs


def find_temp_sensors():
    """Return (description, [[paths for CPU 1], [paths for CPU 2], ...]).

    Uses the CPU hwmon drivers (one device per CPU); without them, each thermal zone is
    treated as its own sensor group.
    """
    groups, drivers = [], []
    for hwmon in sorted(glob.glob(HWMON_GLOB)):
        try:
            with open(os.path.join(hwmon, "name")) as f:
                name = f.read().strip()
        except OSError:
            continue
        if name in CPU_HWMON_NAMES:
            inputs = sorted(glob.glob(os.path.join(hwmon, "temp*_input")))
            if inputs:
                groups.append(_core_inputs(inputs))
                drivers.append(name)
    if groups:
        sensors = sum(len(g) for g in groups)
        return (f"{'/'.join(sorted(set(drivers)))}: {len(groups)} CPU(s), "
                f"{sensors} core sensor(s)"), groups
    zones = sorted(glob.glob(THERMAL_ZONE_GLOB))
    return f"thermal_zone: {len(zones)} zone(s)", [[zone] for zone in zones]


def read_cpu_temp(calculation):
    """Return (temp, sensor description).

    Max: hottest core across all CPUs. Avg: average across CPUs of each CPU's hottest core.
    """
    description, groups = find_temp_sensors()
    per_cpu = []
    for paths in groups:
        temps = [t for t in (_read_millidegrees(p) for p in paths) if t is not None]
        if temps:
            per_cpu.append(max(temps))
    if not per_cpu:
        raise RuntimeError(f"No readable CPU temperature sensors found ({description})")
    if calculation == "Max":
        return int(max(per_cpu) / 1000), description
    return int(sum(per_cpu) / len(per_cpu) / 1000), description


class RollingAverage:
    def __init__(self, size):
        self._values = deque(maxlen=max(1, size))
        self._total = 0

    def add(self, value):
        if len(self._values) == self._values.maxlen:
            self._total -= self._values[0]
        self._values.append(value)
        self._total += value

    @property
    def count(self):
        return len(self._values)

    @property
    def value(self):
        return round(self._total / len(self._values), 2) if self._values else 0.0


# --------------------------------------------------------------------------
# Speed calculation
# --------------------------------------------------------------------------

def clamp(speed, low, high=100):
    return max(low, min(high, speed))


def target_temp_speed(temp, current_speed, settings):
    """Nudge the fan speed to keep temp within TargetTemp +/- Buffer."""
    upper = settings.target_temp + settings.buffer
    lower = settings.target_temp - settings.buffer
    if temp > upper:
        step = temp - upper if settings.shift_by == "distance" else 1
        current_speed += step
    elif temp < lower:
        step = lower - temp if settings.shift_by == "distance" else 1
        current_speed -= step
    return clamp(current_speed, settings.min_fan_speed)


class PIController:
    """Proportional-integral fan control towards TargetTemp.

    The error is measured from the edge of the TargetTemp +/- Buffer band, so inside the band
    the fan speed holds steady and the integral term keeps whatever speed the current load
    needs. Readings are smoothed first, since Max-of-cores readings jump around a lot.
    """

    def __init__(self, settings):
        self.target = settings.target_temp
        self.buffer = settings.buffer
        self.kp = settings.kp
        self.ki = settings.ki
        self.min_speed = settings.min_fan_speed
        self.dt = settings.poll_interval
        self.alpha = self.dt / (settings.smoothing + self.dt)
        self.smoothed = None
        self.integral = None
        self.p_term = 0.0

    def reset(self):
        """Start again from the fans' actual speed, e.g. after the BMC had control."""
        self.integral = None

    def update(self, temp, current_speed):
        if self.smoothed is None:
            self.smoothed = float(temp)
        else:
            self.smoothed += self.alpha * (temp - self.smoothed)

        error = self.smoothed - self.target
        if abs(error) <= self.buffer:
            error = 0.0
        else:
            error -= math.copysign(self.buffer, error)

        # After startup or a reset, the integral starts from the fans' actual speed
        if self.integral is None:
            self.integral = clamp(current_speed, self.min_speed)

        # Anti-windup: stop integrating while the output is pinned at a limit
        integral = self.integral + self.ki * error * self.dt
        output = self.kp * error + integral
        if not ((output > 100 and error > 0) or (output < self.min_speed and error < 0)):
            self.integral = clamp(integral, self.min_speed)

        self.p_term = self.kp * error
        return int(round(clamp(self.p_term + self.integral, self.min_speed)))


def temp_map_speed(temp, temp_map, settings):
    """Look up the fan curve: use the entry for the highest mapped temp <= temp."""
    keys = sorted(temp_map)
    if temp > keys[-1]:
        speed = 100   # hotter than the curve covers: be safe
    elif temp < keys[0]:
        speed = temp_map[keys[0]]
    else:
        speed = temp_map[max(k for k in keys if k <= temp)]
    return clamp(speed, settings.min_fan_speed)


def load_temp_map(path):
    temp_map = {}
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError as e:
        raise ConfigError(f"Can not read TempMap file {path}: {e}")
    for number, line in enumerate(lines, 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        try:
            if len(parts) != 2:
                raise ValueError
            temp, speed = int(parts[0]), int(parts[1])
        except ValueError:
            raise ConfigError(f"{path} line {number}: expected 'temp,speed', got {line!r}")
        if not 0 <= speed <= 100:
            raise ConfigError(f"{path} line {number}: fan speed {speed} must be 0-100")
        temp_map[temp] = speed
    if not temp_map:
        raise ConfigError(f"{path} contains no temperature entries")
    return temp_map


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

_REQUIRED = object()


def load_settings(path, control_type=None, temp_calculation=None):
    # No interpolation: a literal % in a value (e.g. a file name) must not break parsing
    cp = configparser.ConfigParser(interpolation=None)
    try:
        with open(path) as f:
            cp.read_file(f)
    except OSError as e:
        raise ConfigError(f"Can not read {path}: {e}")
    except configparser.Error as e:
        raise ConfigError(f"Can not parse {path}: {e}")

    def raw(section, key, fallback):
        if cp.has_option(section, key):
            return cp.get(section, key).strip()
        if fallback is _REQUIRED:
            raise ConfigError(f"[{section}] {key} is missing")
        return fallback

    def integer(section, key, low, high, fallback=_REQUIRED):
        value = raw(section, key, fallback)
        try:
            value = int(value)
        except ValueError:
            raise ConfigError(f"[{section}] {key} must be a whole number, got {value!r}")
        if not low <= value <= high:
            raise ConfigError(f"[{section}] {key} must be between {low} and {high}, got {value}")
        return value

    def number(section, key, low, high, fallback=_REQUIRED):
        value = raw(section, key, fallback)
        try:
            value = float(value)
        except ValueError:
            raise ConfigError(f"[{section}] {key} must be a number, got {value!r}")
        if not low <= value <= high:
            raise ConfigError(f"[{section}] {key} must be between {low} and {high}, got {value}")
        return value

    def choice(section, key, choices, override=None, fallback=_REQUIRED):
        value = override or raw(section, key, fallback)
        for c in choices:
            if c.lower() == value.lower():
                return c
        raise ConfigError(f"[{section}] {key} must be one of {', '.join(choices)}, got {value!r}")

    def boolean(section, key, fallback):
        try:
            return cp.getboolean(section, key, fallback=fallback)
        except ValueError:
            raise ConfigError(f"[{section}] {key} must be true or false")

    s = SimpleNamespace()
    s.temp_calculation = choice("System", "TemperatureCalculation", TEMP_CALCULATIONS, temp_calculation)
    s.high_temp_cutoff = integer("System", "HighTempCutOff", 30, 110)
    s.cutoff_hysteresis = integer("System", "CutOffHysteresis", 0, 30, fallback="5")
    s.min_fan_speed = integer("System", "MinFanSpeed", 0, 100)
    s.startup_speed = integer("System", "StartupSpeed", s.min_fan_speed, 100)
    s.poll_interval = integer("System", "PollInterval", 1, 3600)
    s.recent_time = integer("System", "RecentTime", 1, 86400)
    s.control_type = choice("System", "ControlType", CONTROL_TYPES, control_type)

    if s.control_type == "TargetTempWithBuffer":
        s.target_temp = integer("TargetTempWithBuffer", "TargetTemp", 20, 100)
        s.buffer = integer("TargetTempWithBuffer", "Buffer", 0, 20)
        s.shift_by = choice("TargetTempWithBuffer", "ShiftBy", SHIFT_BY, fallback="distance")
        if s.shift_by == "pi":
            s.kp = number("TargetTempWithBuffer", "Kp", 0, 50, fallback="5")
            s.ki = number("TargetTempWithBuffer", "Ki", 0, 5, fallback="0.08")
            s.smoothing = number("TargetTempWithBuffer", "Smoothing", 0, 600, fallback="10")
            if s.kp == 0 and s.ki == 0:
                raise ConfigError("[TargetTempWithBuffer] Kp and Ki can not both be 0")
        if s.target_temp + s.buffer >= s.high_temp_cutoff:
            raise ConfigError("[TargetTempWithBuffer] TargetTemp + Buffer must be below "
                              "[System] HighTempCutOff")
    else:
        s.temp_map = load_temp_map(raw("TempMap", "TempMapPath", _REQUIRED))

    s.log_directory = raw("Logging", "LogDirectory", _REQUIRED)
    s.log_name = raw("Logging", "LogName", _REQUIRED)
    s.max_log_size = integer("Logging", "MaxLogSize", 1, 1024)
    # At least 1: Python's rotating log handler never rotates when keeping 0 old files
    s.log_files_to_keep = integer("Logging", "LogFilesToKeep", 1, 1000)
    s.collect_stats = boolean("Logging", "CollectStats", False)
    if s.collect_stats:
        s.stats_directory = raw("Logging", "StatsDirectory", _REQUIRED)
        s.stats_name = raw("Logging", "StatsName", _REQUIRED)
        s.stats_max_log_size = integer("Logging", "StatsMaxLogSize", 1, 1024)
        s.stats_files_to_keep = integer("Logging", "StatsLogFilesToKeep", 1, 1000)

    s.status_file = raw("Monitoring", "StatusFile", DEFAULT_STATUS_FILE)
    s.prometheus_file = raw("Monitoring", "PrometheusFile", "")
    for key, value in (("StatusFile", s.status_file), ("PrometheusFile", s.prometheus_file)):
        if value and not os.path.isabs(value):
            raise ConfigError(f"[Monitoring] {key} must be an absolute path, got {value!r}")
    if s.prometheus_file and not s.prometheus_file.endswith(".prom"):
        raise ConfigError("[Monitoring] PrometheusFile must end in .prom "
                          "(node_exporter only reads *.prom files)")
    return s


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------

STATS_HEADER = "timestamp,fan_speed,temp,mode,smoothed,target,p_term,i_term"


class CsvRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating handler that writes a header line at the top of every new file.

    An existing file with a different header (e.g. from an older version with fewer
    columns) is rotated out first, so columns never mix within one file.
    """

    def __init__(self, *args, header, **kwargs):
        self._header = header
        super().__init__(*args, **kwargs)
        with open(self.baseFilename) as f:
            first_line = f.readline().rstrip("\n")
        if first_line != header:
            self.doRollover()

    def _open(self):
        stream = super()._open()
        if stream.tell() == 0:
            stream.write(self._header + "\n")
            stream.flush()
        return stream


def setup_logging(s):
    os.makedirs(s.log_directory, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        os.path.join(s.log_directory, s.log_name),
        maxBytes=s.max_log_size * 1024 * 1024, backupCount=s.log_files_to_keep)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                                           "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)

    if s.collect_stats:
        os.makedirs(s.stats_directory, exist_ok=True)
        stats_handler = CsvRotatingFileHandler(
            os.path.join(s.stats_directory, s.stats_name),
            maxBytes=s.stats_max_log_size * 1024 * 1024, backupCount=s.stats_files_to_keep,
            header=STATS_HEADER)
        stats_handler.setFormatter(logging.Formatter("%(asctime)s,%(message)s",
                                                     "%Y-%m-%d %H:%M:%S"))
        stats_log.addHandler(stats_handler)
        stats_log.setLevel(logging.INFO)
        stats_log.propagate = False


def format_duration(seconds):
    if seconds % 3600 == 0:
        return f"{seconds // 3600}hr"
    if seconds % 60 == 0:
        return f"{seconds // 60}min"
    return f"{seconds}s"


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Fan Manager for Dell Servers.")
    parser.add_argument("--ControlType", "-T", default=None, choices=CONTROL_TYPES,
                        help="Control Type (overrides config file)")
    parser.add_argument("--ConfigFile", "-C", default="/etc/fan-manager/conf.d/default.conf",
                        help="Path to Configuration File")
    parser.add_argument("--TemperatureCalculation", "-A", default=None, choices=TEMP_CALCULATIONS,
                        help="Value to use for Temperature calculation (overrides config file)")
    parser.add_argument("--status", action="store_true",
                        help="Show the running service's status and exit")
    parser.add_argument("--json", action="store_true",
                        help="With --status, print the raw status as JSON")
    return parser.parse_args(argv)


def _format_age(seconds):
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86400
    if days:
        return f"{days}d {hours % 24}h"
    if hours:
        return f"{hours}h {minutes % 60}m"
    return f"{minutes}m"


def show_status(args):
    """Print the status written by the running service.

    Exit codes: 0 running, 1 status stale or unreadable, 3 not running.
    """
    try:
        path = load_settings(args.ConfigFile).status_file
    except ConfigError:
        path = DEFAULT_STATUS_FILE
    if not path:
        print("The status file is turned off ([Monitoring] StatusFile is empty)")
        return 1
    try:
        with open(path) as f:
            st = json.load(f)
        age = time.time() - st["updated"]
    except FileNotFoundError:
        print(f"Fan Manager is not running (no status file at {path})")
        return 3
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"Can not read status file {path}: {e}")
        return 1

    stale = age > max(3 * st.get("poll_interval", 2), 30)
    if args.json:
        print(json.dumps(st, indent=2))
        return 1 if stale else 0

    def deg(value):
        return "-" if value is None else f"{value}°C"

    modes = {"manual": "manual control", "cutoff": "BMC control (above HighTempCutOff)",
             "sensor-failure": "BMC control (temperature unreadable)",
             "bmc": "BMC control (could not take manual control)"}
    control = st.get("control_type", "?")
    if st.get("shift_by"):
        control += f", ShiftBy={st['shift_by']}"
    state = f"NOT UPDATING, last update {_format_age(age)} ago" if stale else \
        f"running, updated {_format_age(age)} ago"
    print(f"Fan Manager: {state}")
    print(f"  Mode:         {modes.get(st.get('mode'), st.get('mode'))} ({control})")
    temp_line = f"{deg(st.get('temp'))} ({st.get('temp_calculation')})"
    if st.get("smoothed") is not None:
        temp_line += f", smoothed {deg(st['smoothed'])}"
    if st.get("target") is not None:
        temp_line += f", target {st['target']}±{st.get('buffer')}°C"
    print(f"  Temperature:  {temp_line}")
    print(f"  Fan speed:    {'-' if st.get('fan_speed') is None else str(st['fan_speed']) + '%'}")
    print(f"  Averages:     24hr {deg(st.get('avg_24h'))}, "
          f"{st.get('recent_window')} {deg(st.get('avg_recent'))}")
    if st.get("i_term") is not None:
        print(f"  PI terms:     P {st.get('p_term')}, I {st['i_term']}")
    print(f"  Cutoff:       {deg(st.get('high_temp_cutoff'))} "
          f"(resumes at {deg(st.get('resume_below'))})")
    print(f"  Sensors:      {st.get('sensors')}")
    if st.get("sensor_failures"):
        print(f"  Failed reads: {st['sensor_failures']} in a row")
    if st.get("started"):
        print(f"  Uptime:       {_format_age(st['updated'] - st['started'])} (pid {st.get('pid')})")
    return 1 if stale else 0


def write_atomic(path, text):
    """Write a file so readers never see it half-written."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


MODES = ("manual", "cutoff", "sensor-failure", "bmc")

# (metric name, status key, help text)
PROMETHEUS_GAUGES = (
    ("temperature_celsius", "temp", "CPU temperature used for control"),
    ("temperature_smoothed_celsius", "smoothed", "Smoothed temperature used by the PI controller"),
    ("target_temperature_celsius", "target", "TargetTemp setting"),
    ("fan_speed_percent", "fan_speed", "Fan speed set by Fan Manager (absent under BMC control)"),
    ("temperature_avg_24h_celsius", "avg_24h", "Average temperature over the last 24 hours"),
    ("temperature_avg_recent_celsius", "avg_recent", "Average temperature over RecentTime"),
    ("high_temp_cutoff_celsius", "high_temp_cutoff", "HighTempCutOff setting"),
    ("pi_proportional_percent", "p_term", "PI controller proportional term"),
    ("pi_integral_percent", "i_term", "PI controller integral term"),
    ("sensor_failures", "sensor_failures", "Failed temperature reads in a row"),
    ("start_time_seconds", "started", "Unix time Fan Manager started"),
    ("last_update_seconds", "updated", "Unix time of the last poll"),
)


def prometheus_text(status):
    lines = []
    for name, key, help_text in PROMETHEUS_GAUGES:
        if status.get(key) is not None:
            lines += [f"# HELP fan_manager_{name} {help_text}",
                      f"# TYPE fan_manager_{name} gauge",
                      f"fan_manager_{name} {status[key]}"]
    lines += ["# HELP fan_manager_mode Current control mode (1 for the active mode)",
              "# TYPE fan_manager_mode gauge"]
    lines += [f'fan_manager_mode{{mode="{m}"}} {int(status["mode"] == m)}' for m in MODES]
    return "\n".join(lines) + "\n"


class FanManager:
    """The control loop's state. poll() runs one temperature check and fan update."""

    def __init__(self, settings, controller, read_temp=None):
        self.s = settings
        self.controller = controller
        self.read_temp = read_temp or (lambda: read_cpu_temp(settings.temp_calculation))
        self.daily = RollingAverage(round(86400 / settings.poll_interval))
        self.recent = RollingAverage(round(settings.recent_time / settings.poll_interval))
        self.recent_label = format_duration(settings.recent_time)
        self.resume_below = settings.high_temp_cutoff - settings.cutoff_hysteresis
        self.in_cutoff = False
        self.sensor_failures = 0
        self.sensor_source = None
        self.started = time.time()
        self._publish_failed = set()
        self.pi = (PIController(settings) if settings.control_type == "TargetTempWithBuffer"
                   and settings.shift_by == "pi" else None)

    def start(self):
        log.info("Starting Fan Manager: %s control, %s temp",
                 self.s.control_type, self.s.temp_calculation)
        if not self.controller.take_control(self.s.startup_speed):
            log.error("Could not take manual fan control at startup, will retry")

    def _hand_to_bmc(self):
        if self.controller.manual is not False:
            self.controller.release()

    @property
    def mode(self):
        if self.sensor_failures:
            return "sensor-failure"
        if self.in_cutoff:
            return "cutoff"
        return "manual" if self.controller.manual else "bmc"

    def poll(self):
        s, controller = self.s, self.controller
        try:
            temp, source = self.read_temp()
        except RuntimeError as e:
            self.sensor_failures += 1
            if self.sensor_failures >= SENSOR_FAILURE_LIMIT:
                raise RuntimeError(f"Temperature unreadable for {self.sensor_failures} polls "
                                   f"in a row: {e}") from e
            log.error("Can not read temperature (%d/%d): %s - fan control is with the BMC",
                      self.sensor_failures, SENSOR_FAILURE_LIMIT, e)
            self._hand_to_bmc()
            self.publish(None)
            return
        if self.sensor_source is None:
            log.info("Reading temperatures from %s", source)
        elif source != self.sensor_source:
            log.warning("Temperature sensors changed: now %s (was %s)", source,
                        self.sensor_source)
        self.sensor_source = source
        if self.sensor_failures:
            log.info("Temperature readings restored, resuming control")
            self.sensor_failures = 0
            if self.pi:
                self.pi.reset()

        self.daily.add(temp)
        self.recent.add(temp)

        if not self.in_cutoff and temp > s.high_temp_cutoff:
            self.in_cutoff = True
            log.warning("Temp %s above HighTempCutOff %s, handing fan control to the BMC "
                        "until it drops to %s", temp, s.high_temp_cutoff, self.resume_below)
        elif self.in_cutoff and temp <= self.resume_below:
            self.in_cutoff = False
            log.info("Temp %s back to %s or below, resuming manual control at 100%%",
                     temp, self.resume_below)
            controller.take_control(100)
            if self.pi:
                self.pi.reset()

        if self.in_cutoff:
            self._hand_to_bmc()
            status = "BMC control"
        else:
            if s.control_type == "TargetTempWithBuffer":
                baseline = controller.speed if controller.speed is not None else s.startup_speed
                if self.pi:
                    wanted = self.pi.update(temp, baseline)
                else:
                    wanted = target_temp_speed(temp, baseline, s)
            else:
                wanted = temp_map_speed(temp, s.temp_map, s)
            controller.apply(wanted)
            status = (f"Fan Speed: {controller.speed}%" if controller.speed is not None
                      else "Fan Speed: unknown")
            if self.pi:
                status += f"\tSmoothed: {self.pi.smoothed:.1f}"

        log.info("Temp: %s\t%s\t24hr Avg: %s\t%s Avg: %s",
                 temp, status, self.daily.value, self.recent_label, self.recent.value)
        snapshot = self.publish(temp)
        if s.collect_stats:
            row = [snapshot[k] for k in ("fan_speed", "temp", "mode", "smoothed", "target",
                                         "p_term", "i_term")]
            stats_log.info("%s", ",".join("" if v is None else str(v) for v in row))

    def snapshot(self, temp):
        s, pi, controller = self.s, self.pi, self.controller
        target_mode = s.control_type == "TargetTempWithBuffer"
        have_temps = temp is not None or self.daily.count > 0
        return {
            "updated": round(time.time(), 3),
            "started": round(self.started, 3),
            "pid": os.getpid(),
            "poll_interval": s.poll_interval,
            "mode": self.mode,
            "control_type": s.control_type,
            "shift_by": s.shift_by if target_mode else None,
            "temp_calculation": s.temp_calculation,
            "temp": temp,
            "smoothed": round(pi.smoothed, 1) if pi and pi.smoothed is not None else None,
            "target": s.target_temp if target_mode else None,
            "buffer": s.buffer if target_mode else None,
            "fan_speed": controller.speed if controller.manual else None,
            "avg_24h": self.daily.value if have_temps else None,
            "avg_recent": self.recent.value if have_temps else None,
            "recent_window": self.recent_label,
            "high_temp_cutoff": s.high_temp_cutoff,
            "resume_below": self.resume_below,
            "p_term": round(pi.p_term, 2) if pi and pi.integral is not None else None,
            "i_term": round(pi.integral, 2) if pi and pi.integral is not None else None,
            "sensors": self.sensor_source,
            "sensor_failures": self.sensor_failures,
        }

    def publish(self, temp):
        """Write the status file and Prometheus metrics; return the snapshot."""
        snapshot = self.snapshot(temp)
        outputs = ((self.s.status_file, lambda: json.dumps(snapshot, indent=2) + "\n"),
                   (self.s.prometheus_file, lambda: prometheus_text(snapshot)))
        for path, render in outputs:
            if not path:
                continue
            try:
                write_atomic(path, render())
                self._publish_failed.discard(path)
            except OSError as e:
                if path not in self._publish_failed:   # log once, not every poll
                    log.error("Can not write %s: %s", path, e)
                    self._publish_failed.add(path)
        return snapshot


def run(settings, controller):
    manager = FanManager(settings, controller)
    manager.start()
    sd_notify("READY=1")
    while True:
        sleep_with_watchdog(settings.poll_interval)
        manager.poll()


def main(argv=None):
    args = parse_args(argv)
    if args.status:
        return show_status(args)
    try:
        settings = load_settings(args.ConfigFile, args.ControlType, args.TemperatureCalculation)
    except ConfigError as e:
        print(f"Invalid configuration: {e}", file=sys.stderr)
        return 1

    if shutil.which("ipmitool") is None:
        print("ipmitool not found in PATH", file=sys.stderr)
        return 1

    try:
        setup_logging(settings)
    except OSError as e:
        print(f"Can not open log files: {e}", file=sys.stderr)
        return 1

    signal.signal(signal.SIGTERM, handle_sigterm)
    controller = FanController()
    try:
        run(settings, controller)
    except KeyboardInterrupt:
        return 0
    except Exception:
        log.exception("Fan Manager crashed")
        return 1
    finally:
        sd_notify("STOPPING=1")
        # Always hand control back to the BMC; ExecStopPost in the service is the backstop.
        if not controller.release():
            log.error("Could not hand fan control back to the BMC")
        log.info("Fan Manager stopped")
        logging.shutdown()


if __name__ == "__main__":
    sys.exit(main())
