#!/usr/bin/python3
"""Fan Manager for Dell PowerEdge servers.

Reads CPU temperatures and drives the chassis fans through ipmitool raw
commands, either holding a target temperature or following a fan curve.
Control is handed back to the BMC on exit and above HighTempCutOff.
"""

import argparse
import configparser
import glob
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


def find_temp_sensors():
    """Return (source, [paths]). Prefers CPU hwmon drivers, falls back to thermal zones."""
    paths = []
    for hwmon in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        try:
            with open(os.path.join(hwmon, "name")) as f:
                name = f.read().strip()
        except OSError:
            continue
        if name in CPU_HWMON_NAMES:
            paths.extend(sorted(glob.glob(os.path.join(hwmon, "temp*_input"))))
    if paths:
        return "hwmon", paths
    return "thermal_zone", sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp"))


def read_cpu_temp(calculation):
    source, paths = find_temp_sensors()
    temps = [t for t in (_read_millidegrees(p) for p in paths) if t is not None]
    if not temps:
        raise RuntimeError(f"No readable CPU temperature sensors found (looked in {source})")
    if calculation == "Max":
        return int(max(temps) / 1000)
    return int(sum(temps) / len(temps) / 1000)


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

        return int(round(clamp(self.kp * error + self.integral, self.min_speed)))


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
    s.log_files_to_keep = integer("Logging", "LogFilesToKeep", 0, 1000)
    s.collect_stats = boolean("Logging", "CollectStats", False)
    if s.collect_stats:
        s.stats_directory = raw("Logging", "StatsDirectory", _REQUIRED)
        s.stats_name = raw("Logging", "StatsName", _REQUIRED)
        s.stats_max_log_size = integer("Logging", "StatsMaxLogSize", 1, 1024)
        s.stats_files_to_keep = integer("Logging", "StatsLogFilesToKeep", 0, 1000)
    return s


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------

class CsvRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating handler that writes a header line at the top of every new file."""

    def __init__(self, *args, header, **kwargs):
        self._header = header
        super().__init__(*args, **kwargs)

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
            header="timestamp,fan_speed,temp")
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
    return parser.parse_args(argv)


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
        self.pi = (PIController(settings) if settings.control_type == "TargetTempWithBuffer"
                   and settings.shift_by == "pi" else None)

    def start(self):
        source, paths = find_temp_sensors()
        log.info("Starting Fan Manager: %s control, %s temp from %d %s sensor(s)",
                 self.s.control_type, self.s.temp_calculation, len(paths), source)
        if not self.controller.take_control(self.s.startup_speed):
            log.error("Could not take manual fan control at startup, will retry")

    def _hand_to_bmc(self):
        if self.controller.manual is not False:
            self.controller.release()

    def poll(self):
        s, controller = self.s, self.controller
        try:
            temp = self.read_temp()
        except RuntimeError as e:
            self.sensor_failures += 1
            if self.sensor_failures >= SENSOR_FAILURE_LIMIT:
                raise RuntimeError(f"Temperature unreadable for {self.sensor_failures} polls "
                                   f"in a row: {e}") from e
            log.error("Can not read temperature (%d/%d): %s - fan control is with the BMC",
                      self.sensor_failures, SENSOR_FAILURE_LIMIT, e)
            self._hand_to_bmc()
            return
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
        if s.collect_stats:
            stats_log.info("%s,%s", controller.speed if controller.manual else "", temp)


def run(settings, controller):
    manager = FanManager(settings, controller)
    manager.start()
    sd_notify("READY=1")
    while True:
        sleep_with_watchdog(settings.poll_interval)
        manager.poll()


def main(argv=None):
    args = parse_args(argv)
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
