#!/bin/sh
# Synology DSM → Control Panel → Task Scheduler → Create → Scheduled Task → User-defined script.
# User: root. Schedule: e.g. every 6 hours. Command:
#   sh /volume1/docker/remini-dl/scripts/synology-task.sh
# Enable "Send run details by email" + "only when the script terminates abnormally" to get alerts
# on exit codes 1 (some downloads failed), 2 (login expired: re-run `login`), 3 (fatal).
set -u
cd /volume1/docker/remini-dl || exit 3

log=$(mktemp) || exit 3
trap 'rm -f "$log"' EXIT

# -T: Task Scheduler runs without a terminal; don't let compose try to allocate one.
/usr/local/bin/docker compose run --rm -T remini-dl run >"$log" 2>&1
code=$?
cat "$log"

# Synology Photos doesn't notice files written from Docker, so ask it to index the library folder
# when the export added or changed files. Its line looks like "Export: ..., exported 3, ...".
INDEX_TOOL=/var/packages/SynologyPhotos/target/usr/bin/synofoto-bin-index-tool
library=$(sed -n 's/^REMINI_LIBRARY=//p' .env 2>/dev/null | tail -n 1 | tr -d "\"'")
if grep -Eq '^Export: .*(exported|retagged) [1-9]' "$log" \
    && [ -x "$INDEX_TOOL" ] && [ -n "$library" ] && [ -d "$library" ]; then
    echo "Synology Photos: indexing $library"
    "$INDEX_TOOL" -t basic_reindex -i "$library" || echo "Synology Photos: indexing failed" >&2
fi

exit "$code"
