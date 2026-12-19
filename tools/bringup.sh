#!/bin/bash
# After the camera has booted, bring up a root shell (cfwsh).
# Needed after every reboot until the setup is made persistent. Run as root on
# the Linux host that is connected to the camera's AP.
#
# Note: TMPD (20002) accepts a single connection, and a connection abandoned
#       midway can block it for over a minute. So no bare TCP probe is done;
#       the real procedure itself is retried instead.
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
CAM=192.168.191.1
# nmcli connection profile for the camera's AP, and the Wi-Fi interface it uses.
# Override from the environment: CON=myprofile IFACE=wlan0 sudo -E ./bringup.sh
CON="${CON:-tapocam}"
IFACE="${IFACE:-wlan1}"

echo "== Wi-Fi connection (TMPD only accepts connections when the address comes from DHCP)"
nmcli --wait 45 con up "$CON" >/dev/null 2>&1
ip -br addr show "$IFACE" | sed 's/^/   /'

echo "== Waiting for TMPD to respond"
ok=0
for i in $(seq 1 10); do
    if python3 "$DIR/camtool.py" shell "echo ok" --timeout 45 >/dev/null 2>&1; then
        echo "   responding (attempt $i)"
        ok=1
        break
    fi
    echo "   attempt $i: no response yet"
    sleep 20
done
[ "$ok" = 1 ] || { echo "   TMPD is not responding. Check factory_mode" >&2; exit 1; }

echo "== Sending cfwsh"
python3 "$DIR/camtool.py" push "$DIR/cfwsh" /tmp/cfwsh --timeout 300 | sed 's/^/   /'

echo "== Starting cfwsh"
python3 "$DIR/camtool.py" shell "chmod 755 /tmp/cfwsh;/tmp/cfwsh 2323" --timeout 45 >/dev/null 2>&1
sleep 3

if timeout 5 bash -c "echo >/dev/tcp/$CAM/2323" 2>/dev/null; then
    echo "== Done: root shell is available"
    python3 "$DIR/rsh.py" "id; uptime" | tail -3 | sed 's/^/   /'
else
    echo "== cfwsh did not start" >&2
    exit 1
fi
