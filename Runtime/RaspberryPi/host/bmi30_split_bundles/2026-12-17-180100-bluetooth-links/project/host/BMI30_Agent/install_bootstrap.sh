#!/bin/bash
# Install only the agent's startup prerequisites. Preserve enrolled identities.
set -euo pipefail
package="$(cd -- "$(dirname -- "$0")" && pwd)"
[[ "$EUID" == 0 ]]
(cd "$package" && sha256sum --check --quiet SHA256SUMS.txt)
install -d -m 0755 /usr/local/share/bmi30-agent /etc/tmpfiles.d /etc/systemd/system/bmi30-agent.service.d
install -m 0644 "$package/config/config.example.json" /usr/local/share/bmi30-agent/config.example.json
install -m 0644 "$package/systemd/bmi30-agent-bootstrap.conf" /etc/tmpfiles.d/bmi30-agent-bootstrap.conf
install -m 0644 "$package/systemd/bmi30-agent-prepare.service" /etc/systemd/system/bmi30-agent-prepare.service
install -m 0644 "$package/systemd/10-bmi30-agent-prepare.conf" /etc/systemd/system/bmi30-agent.service.d/10-bmi30-agent-prepare.conf
systemctl daemon-reload
systemctl start bmi30-agent-prepare.service
