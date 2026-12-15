#!/bin/bash
set -e

# Ensure state, artifact, and log directories exist
mkdir -p /opt/trillionaire/logs \
         /opt/trillionaire/research_lab \
         /opt/trillionaire/research_lab/artifacts \
         /opt/trillionaire/research_lab/data_store \
         /opt/trillionaire/research_lab/deep_stock_lab \
         /opt/trillionaire/sentinel \
         /opt/trillionaire/sentinel/artifacts

# Fix permissions on host-mounted volumes so both host ubuntu (1000) & container trillionaire (10001) have full read/write
chown -R trillionaire:trillionaire /opt/trillionaire/logs \
                                   /opt/trillionaire/research_lab \
                                   /opt/trillionaire/sentinel 2>/dev/null || true

chmod -R u+rwX,g+rwX,o+rwX /opt/trillionaire/logs \
                           /opt/trillionaire/research_lab \
                           /opt/trillionaire/sentinel 2>/dev/null || true

# Drop privileges and execute CMD as user trillionaire
if command -v gosu >/dev/null 2>&1; then
    exec gosu trillionaire "$@"
else
    exec su -s /bin/bash trillionaire -c 'exec "$@"' -- "$@"
fi
