#!/bin/sh
# Manual one-shot task. No timer is created. Default is read-only.
set -eu
cd /opt/crm-sales-agent/app/backend
exec systemd-run --unit=crm-jst-history --collect --working-directory="$PWD" \
    -p MemoryHigh=2G -p MemoryMax=3G -p MemorySwapMax=0 -p CPUQuota=100% \
    -p TasksMax=256 -p Nice=10 -p RuntimeMaxSec=6h -p KillMode=control-group \
    "$PWD/.venv/bin/python" -Bu /opt/crm-jst-browser-login/history.py "$@"
