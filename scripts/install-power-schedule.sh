#!/usr/bin/env bash
# Install the scheduled power helper and a scoped NOPASSWD sudoers rule.
# Run with sudo:  sudo ./scripts/install-power-schedule.sh
#
# Same pattern as install-rapl-helper.sh: the helper is a fixed-vocabulary
# script owned by root, and the sudoers rule authorises only that exact path,
# so the unprivileged service user can arm the RTC alarm and power off the
# machine without holding any other root privileges.  No password is stored
# in the project or in the config file.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_USER="${SUDO_USER:-${USER}}"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "run this script with sudo" >&2
    exit 1
fi

if [[ ! -f "$ROOT/deploy/power-schedule" ]]; then
    echo "missing $ROOT/deploy/power-schedule" >&2
    exit 1
fi

install -d -o root -g root -m 0755 /usr/local/lib/power-monitor
install -o root -g root -m 0755 "$ROOT/deploy/power-schedule" /usr/local/lib/power-monitor/power-schedule

cat > /etc/sudoers.d/power-monitor-schedule <<EOF
# Managed by scripts/install-power-schedule.sh. Do not edit by hand.
# The helper only arms the RTC wake alarm and powers the machine off.
$TARGET_USER ALL=(root) NOPASSWD: /usr/local/lib/power-monitor/power-schedule
EOF
chown root:root /etc/sudoers.d/power-monitor-schedule
chmod 0440 /etc/sudoers.d/power-monitor-schedule
visudo -cf /etc/sudoers.d/power-monitor-schedule

echo "installed for user: $TARGET_USER"

# Verify through the same path the service uses: the target user runs the
# helper via `sudo -n`.  This also proves the sudoers rule is effective.
if sudo -u "$TARGET_USER" -n sudo -n /usr/local/lib/power-monitor/power-schedule check; then
    echo "power-schedule helper verified for user: $TARGET_USER"
else
    echo "warning: $TARGET_USER cannot execute the helper via sudo -n" >&2
    exit 1
fi

echo
echo "The web UI (/schedule) and the RTC watchdog will use the helper now."
echo "If the power-monitor service is already running, restart it:"
echo "  sudo systemctl restart power-monitor"