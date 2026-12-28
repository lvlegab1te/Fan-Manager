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
1. Install the dependencies, for example:

       sudo apt install ipmitool python3     # Debian / Ubuntu / Proxmox
       sudo dnf install ipmitool python3     # Fedora / RHEL

2. Clone the repo:

       git clone https://github.com/lvlegab1te/Fan-Manager.git
       cd Fan-Manager

3. Check that your iDRAC accepts the fan commands. This enables manual control, sets the
   fans to 30%, then hands control back to the BMC:

       sudo modprobe -a ipmi_devintf ipmi_si
       sudo ipmitool raw 0x30 0x30 0x01 0x00
       sudo ipmitool raw 0x30 0x30 0x02 0xff 0x1e
       sudo ipmitool raw 0x30 0x30 0x01 0x01

   If these commands fail, Fan-Manager will not work on this server.

4. Run the installer as root:

       sudo ./install.sh

   This will:
   - check that it is running as root and that `ipmitool` and python3 3.7+ are installed
   - create `/etc/fan-manager/conf.d/`, `/opt/fan-manager/` and `/var/log/fan-manager/`
   - copy the default config into `/etc/fan-manager/conf.d/`. An existing config is never
     overwritten; if the default has changed, it is saved alongside as `default.conf.new`
   - install the program to `/opt/fan-manager/` and link it as `/usr/bin/fan-manager`
   - load the `ipmi_devintf` and `ipmi_si` kernel modules, now and at boot
     (`/etc/modules-load.d/fan-manager.conf`)
   - install and enable the `fan-manager` systemd service (it does not start it), pointing
     its fan-control safety net at wherever `ipmitool` is installed

5. Edit `/etc/fan-manager/conf.d/default.conf`. Each option is described in the file.
   If you change `LogDirectory` or `StatsDirectory`, the service also needs permission to
   write there. Run `sudo systemctl edit fan-manager` and add:

       [Service]
       ReadWritePaths=/your/log/folder

   Don't edit `/etc/systemd/system/fan-manager.service` itself: the installer replaces it
   on every install and upgrade, while `systemctl edit` changes are kept.

6. Start the service:

       sudo systemctl start fan-manager

7. Check that it is running:

       systemctl status fan-manager
       tail -f /var/log/fan-manager/fan-manager.log

   Logs go to `/var/log/fan-manager/fan-manager.log`. Startup errors, such as an invalid
   config, go to the journal: `journalctl -u fan-manager`.

## Upgrading
Pull the latest code and run the installer again, then restart the service:

    git pull
    sudo ./install.sh
    sudo systemctl restart fan-manager

Your config is kept. If the installer reports a `default.conf.new`, compare it with your
`default.conf` and copy across any new options you want (missing new options use their
defaults).

Upgrading from a version that installed into `/etc/fan-manager/bin/`: the installer
removes the old files from there and moves the program to `/opt/fan-manager/`. Nothing
else is needed.

# Control types
- **TargetTempWithBuffer**: adjusts the fan speed to hold `TargetTemp` +/- `Buffer`.
  `ShiftBy` picks how:
  - `pi` (default): a PI controller. It reacts in proportion to how far the temperature is
    outside the buffer (`Kp`) and builds up the speed the load needs over time (`Ki`), so
    it settles instead of swinging back and forth. Readings are smoothed first
    (`Smoothing`). The defaults are a starting point; see tuning below.
  - `distance` / `one`: the original behaviour, changing the speed every poll by the
    degrees outside the buffer, or by 1%.
- **TempMap**: a fan curve read from a `temp,fanspeed` file (see `conf.d/default.tm`).

## Tuning the PI controller
Watch `/var/log/fan-manager/fan-manager.log` under a typical load, then:
- Fan speed swinging up and down, or temperature overshooting the target: lower `Ki` first,
  then `Kp`.
- Temperature slow to come back to the target after a load change: raise `Ki`.
- Fans reacting too slowly to sudden heat: raise `Kp` or lower `Smoothing`.
- Fan speed jittering by a few % all the time: raise `Smoothing` or `Buffer`.

Change one value at a time and give each change several minutes.

# Safety
- Fan control is handed back to the BMC whenever the service stops, including on a crash,
  kill or watchdog timeout (via `ExecStopPost` in the service file).
- Above `HighTempCutOff` the BMC is given control until the temperature falls by
  `CutOffHysteresis` degrees; manual control then resumes at 100%.
- If the process hangs (e.g. a stuck ipmitool call), the systemd watchdog restarts it.
- If the CPU temperature can't be read, the BMC is given control until readings return;
  after 10 failed reads in a row the service exits and systemd restarts it.
- If the service fails repeatedly it stops retrying, leaving the fans under BMC control.

# Tests

    python3 -m unittest discover -s tests

# Tested on
Dell R720, R720XD, R730XD
