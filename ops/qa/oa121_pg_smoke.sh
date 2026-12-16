#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
D=$(mktemp -d /tmp/crm-oa-pg.XXXXXX)
PY="$PWD/backend/.venv/bin/python"
PROBE="$PWD/ops/qa/oa121_pg_probe.py"
git archive fa0ed5eaa9334f52b6f025f9dac9d2464991e2eb backend/app backend/alembic backend/alembic.ini | tar -x -C "$D"
initdb -D "$D/pg" -U crm_local -A trust --encoding=UTF8 --locale=C
pg_ctl -D "$D/pg" -l "$D/log" -o "-c listen_addresses='' -k $D" -w start
trap 'pg_ctl -D "$D/pg" -m fast -w stop' EXIT
createdb -h "$D" -U crm_local crm_oa_isolated
cd "$D/backend"
run_isolated() {
  env -i PATH=/usr/bin:/bin PYTHONPATH=. DATABASE_URL="postgresql+asyncpg://crm_local@/crm_oa_isolated?host=$D" "$PY" "$@"
}
run_isolated -m alembic upgrade head
run_isolated "$PROBE"
echo "$D/events.json"
