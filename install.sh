#!/bin/bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "install.sh must be run as root" >&2
    exit 1
fi

# Run from the repo folder regardless of where we were called from
cd "$(dirname "$(readlink -f "$0")")"

IPMITOOL="$(command -v ipmitool || true)"
if [[ -z "$IPMITOOL" ]]; then
    echo "ipmitool is not installed; install it first (e.g. apt install ipmitool / dnf install ipmitool)" >&2
    exit 1
fi
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 7))'; then
    echo "python3 3.7 or newer is required" >&2
    exit 1
fi

## Create folders
mkdir -p /etc/fan-manager/conf.d /opt/fan-manager /var/log/fan-manager

## Config: never overwrite an existing config; put the new default alongside it
for src in ./conf.d/*; do
    dest="/etc/fan-manager/conf.d/$(basename "$src")"
    if [[ ! -e "$dest" ]]; then
        install -m 644 "$src" "$dest"
    elif ! cmp -s "$src" "$dest"; then
        install -m 644 "$src" "$dest.new"
        echo "Kept existing $dest; new default saved as $dest.new"
    fi
done

## Program
install -m 755 ./fan-manager.py /opt/fan-manager/fan-manager.py
ln -sf /opt/fan-manager/fan-manager.py /usr/bin/fan-manager

## Remove files from older installs
rm -f /etc/fan-manager/bin/fan-manager.py /etc/fan-manager/bin/Logger.py
rmdir /etc/fan-manager/bin 2>/dev/null || true

## IPMI kernel modules (needed for /dev/ipmi0), now and at boot
printf 'ipmi_devintf\nipmi_si\n' > /etc/modules-load.d/fan-manager.conf
modprobe ipmi_devintf || echo "Warning: could not load ipmi_devintf" >&2
modprobe ipmi_si || echo "Warning: could not load ipmi_si" >&2

## Service (point ExecStopPost at this system's ipmitool so the safety net works)
## Local changes belong in a drop-in (systemctl edit fan-manager): this file is replaced on reinstall
sed "s#/usr/bin/ipmitool#$IPMITOOL#" ./fan-manager.service > /etc/systemd/system/fan-manager.service
chmod 644 /etc/systemd/system/fan-manager.service
systemctl daemon-reload
systemctl enable fan-manager.service

echo
echo "Installed. Configure /etc/fan-manager/conf.d/default.conf, then run:"
if systemctl is-active --quiet fan-manager.service; then
    echo "  systemctl restart fan-manager"
else
    echo "  systemctl start fan-manager"
fi
