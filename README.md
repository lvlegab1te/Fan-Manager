# Fan-Manager
Python fan manager for Dell PowerEdge servers. Reads the CPU temperature and sets the chassis
fan speed over IPMI, either holding a target temperature or following a fan curve.

# Dependencies
- ipmitool
- python3 (3.7 or newer, standard library only)
- systemd

The `ipmitool raw 0x30 0x30 ...` fan commands are not supported on every iDRAC firmware
(some newer iDRAC 9 firmware removed them). Check that
`ipmitool raw 0x30 0x30 0x01 0x00` works on your server before relying on this.

# Install
Run the included installer from the cloned repo as root:

    sudo ./install.sh

This will:
- create `/etc/fan-manager/conf.d/`, `/opt/fan-manager/` and `/var/log/fan-manager/`
- copy the default config into `/etc/fan-manager/conf.d/`. An existing config is never
  overwritten; if the default has changed, it is saved alongside as `default.conf.new`
- install the program to `/opt/fan-manager/` and link it as `/usr/bin/fan-manager`
- load the `ipmi_devintf` and `ipmi_si` kernel modules, now and at boot
- install and enable the `fan-manager` systemd service

Configure via `/etc/fan-manager/conf.d/default.conf`, then start with

    systemctl start fan-manager

Logs go to `/var/log/fan-manager/fan-manager.log`; startup errors (such as an invalid config)
go to the journal: `journalctl -u fan-manager`.

# Control types
- **TargetTempWithBuffer**: raises or lowers the fan speed each poll to hold
  `TargetTemp` +/- `Buffer`.
- **TempMap**: a fan curve read from a `temp,fanspeed` file (see `conf.d/default.tm`).

# Safety
- Fan control is handed back to the BMC whenever the service stops, including on a crash,
  kill or watchdog timeout (via `ExecStopPost` in the service file).
- Above `HighTempCutOff` the BMC is given control until the temperature falls by
  `CutOffHysteresis` degrees; manual control then resumes at 100%.
- If the process hangs (e.g. a stuck ipmitool call), the systemd watchdog restarts it.
- If the service fails repeatedly it stops retrying, leaving the fans under BMC control.

# Tests

    python3 -m unittest discover -s tests

# Tested on
Dell R720, R720XD, R730XD
