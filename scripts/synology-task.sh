#!/bin/sh
# Synology DSM → Control Panel → Task Scheduler → Create → Scheduled Task → User-defined script.
# User: root. Schedule: e.g. every 6 hours. Command:
#   sh /volume1/docker/remini-dl/scripts/synology-task.sh
# Enable "Send run details by email" + "only when the script terminates abnormally" to get alerts
# on exit codes 1 (some downloads failed), 2 (login expired: re-run `login`), 3 (fatal).
set -u
cd /volume1/docker/remini-dl || exit 3
# -T: Task Scheduler runs without a terminal; don't let compose try to allocate one.
/usr/local/bin/docker compose run --rm -T remini-dl run
