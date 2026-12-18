#!/bin/bash
# Install the production agent without requiring an online or approved Hub.
set -euo pipefail
PACKAGE_VERSION="0.2.7"
package="$(cd -- "$(dirname -- "$0")" && pwd)"
server=https://www.teiots.net/bmi30
local_port=80
reset=0
while (($#)); do
    case "$1" in
        --server) server=${2:?missing server}; shift 2 ;;
        --local-port) local_port=${2:?missing port}; shift 2 ;;
        --reset-identity) reset=1; shift ;;
        --enable-agent) shift ;; # Compatibility; ordinary installation enables it too.
        -h|--help) echo 'install_bmi30_agent.sh [--server URL] [--local-port PORT] [--enable-agent] [--reset-identity]'; exit 0 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done
[[ "$EUID" == 0 && "$server" == https://www.teiots.net/bmi30 ]]
[[ "$local_port" =~ ^[0-9]{1,5}$ ]] && ((10#$local_port >= 1 && 10#$local_port <= 65535)) || exit 2
for executable in python3 systemctl ssh-keygen install sha256sum flock; do command -v "$executable" >/dev/null; done
(cd "$package" && sha256sum --check --quiet SHA256SUMS.txt)
exec 9>/run/bmi30-agent-install.lock
flock -x 9

conf=/etc/bmi30-agent
state=/var/lib/bmi30-agent
app=/opt/bmi30-agent
unit_dir=/etc/systemd/system
backups=/var/backups/bmi30-agent
install -d -m 0700 "$backups" "$conf" "$state"
install -d -m 0755 "$app"
backup=$(mktemp -d "$backups/install-XXXXXXXX")
legacy=("$unit_dir/bmi30-reverse-tunnel.service" /usr/local/bin/bmi30-reverse-tunnel
        /etc/bmi30/reverse_tunnel.env /home/techaid/.ssh/id_ed25519_bmi30_tunnel
        /home/techaid/.ssh/id_ed25519_bmi30_tunnel.pub /home/techaid/.ssh/known_hosts_bmi30_tunnel)
for old in "$conf" "$state" "$app" "$unit_dir/bmi30-agent.service" "$unit_dir/bmi30-tunnel.service" \
        /usr/local/sbin/bmi30-agent-ctl "${legacy[@]}"; do
    if [[ -e "$old" || -L "$old" ]]; then
        mkdir -p "$backup$(dirname -- "$old")"
        cp -a -- "$old" "$backup$old"
    fi
done

# Finish all identity changes with the daemon stopped. The agent performs its
# hardware-bound reconciliation under its own lock before the first network request.
systemctl stop bmi30-agent.service 2>/dev/null || {
    [[ "$(systemctl show bmi30-agent.service -p ActiveState --value)" == inactive ]]
}
systemctl disable --now bmi30-tunnel.service >/dev/null 2>&1 || {
    [[ "$(systemctl show bmi30-tunnel.service -p ActiveState --value)" == inactive ]]
}
systemctl disable --now bmi30-reverse-tunnel.service >/dev/null 2>&1 || true
rm -f -- "${legacy[@]}"
if ((reset)); then
    rm -f -- "$conf/id_ed25519" "$conf/id_ed25519.pub" "$conf/tunnel.env" "$conf/known_hosts" \
        "$state/device_api_token" "$state/bound_raspberry_serial" "$state/state.json"
else
    python3 -I "$package/restore_agent_identity.py"
fi

python3 - "$package/config/config.example.json" "$conf/config.json" "$local_port" <<'PY'
import json
import os
from pathlib import Path
import sys
import tempfile

defaults, destination = map(Path, sys.argv[1:3])
config = json.loads(defaults.read_bytes())
if destination.exists():
    try:
        previous = json.loads(destination.read_bytes())
    except (ValueError, UnicodeError):
        previous = {}
    if isinstance(previous, dict):
        for key in ("heartbeat_seconds", "auth_error_retry_seconds", "request_timeout_seconds"):
            interval = previous.get(key)
            if type(interval) is int and interval > 0:
                config[key] = interval
config["local_port"] = int(sys.argv[3])
with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
    temp = Path(output.name)
    output.write((json.dumps(config, indent=2, sort_keys=True) + "\n").encode())
    output.flush()
    os.fsync(output.fileno())
try:
    os.replace(temp, destination)
finally:
    temp.unlink(missing_ok=True)
PY

install -m 0755 "$package/src/bmi30_agent.py" "$app/bmi30_agent.py"
install -m 0755 "$package/src/run_bmi30_tunnel.sh" "$app/run_bmi30_tunnel.sh"
install -m 0644 "$package/VERSION" "$app/VERSION"
install -m 0755 "$package/src/bmi30-agent-ctl" /usr/local/sbin/bmi30-agent-ctl
systemctl unmask bmi30-agent.service bmi30-tunnel.service >/dev/null
"$package/install_bootstrap.sh"
install -m 0644 "$package/systemd/bmi30-agent.service" "$unit_dir/bmi30-agent.service"
install -m 0644 "$package/systemd/bmi30-tunnel.service" "$unit_dir/bmi30-tunnel.service"
systemctl daemon-reload
systemctl enable --now --no-block bmi30-agent.service >/dev/null
printf 'BMI30 Agent %s enabled; backup: %s\n' "$PACKAGE_VERSION" "$backup"
