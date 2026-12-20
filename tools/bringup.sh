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

have_cam_ip() {
    ip -4 -o addr show dev "$IFACE" 2>/dev/null | grep -q 'inet 192\.168\.191\.'
}

# The camera's AP can take half a minute to come back after a reboot, and
# `nmcli con up` fails outright when it is not there yet. Retry the connection
# on every pass instead of spending the TMPD attempts on a dead link.
connect() {
    have_cam_ip && return 0
    nmcli --wait 45 con up "$CON" >/dev/null 2>&1
    sleep 2
    have_cam_ip
}

echo "== Wi-Fi connection (TMPD only accepts connections when the address comes from DHCP)"
connect || true
ip -br addr show "$IFACE" 2>/dev/null | sed 's/^/   /'

echo "== Waiting for TMPD to respond"
ok=0
for i in $(seq 1 10); do
    if connect && python3 "$DIR/camtool.py" shell "echo ok" --timeout 45 >/dev/null 2>&1; then
        echo "   responding (attempt $i)"
        ok=1
        break
    fi
    if have_cam_ip; then
        echo "   attempt $i: no response yet"
    else
        echo "   attempt $i: no camera link yet"
    fi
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
