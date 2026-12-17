#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
D=$(mktemp -d /tmp/crm-oa-pg.XXXXXX)
cleanup() {
  if [[ -f "$D/pg/postmaster.pid" ]]; then
    pg_ctl -D "$D/pg" -m fast -w stop || return 1
  fi
  rm -rf -- "${D:?}"
}
trap cleanup EXIT
PY="$PWD/backend/.venv/bin/python"
PROBE="$PWD/ops/qa/oa121_pg_probe.py"
if [[ "${CRM_QA_WORKTREE:-0}" == 1 ]]; then
  echo "Testing CRM working tree"
  tar --exclude='__pycache__' --exclude='*.pyc' --exclude='.env*' -cf - backend/app backend/alembic backend/alembic.ini | tar -xf - -C "$D"
else
  git archive HEAD backend/app backend/alembic backend/alembic.ini | tar -x -C "$D"
fi
initdb -D "$D/pg" -U crm_local -A trust --encoding=UTF8 --locale=C
pg_ctl -D "$D/pg" -l "$D/log" -o "-c listen_addresses='' -k $D" -w start
createdb -h "$D" -U crm_local crm_oa_isolated
cd "$D/backend"
run_isolated() {
  env -i PATH=/usr/bin:/bin PYTHONPATH=. DATABASE_URL="postgresql+asyncpg://crm_local@/crm_oa_isolated?host=$D" "$PY" "$@"
}
run_isolated -m alembic upgrade head
run_isolated "$PROBE"
if [[ -n "${CRM_EVENTS_OUT:-}" ]]; then
  (set -C; cat "$D/events.json" > "$CRM_EVENTS_OUT")
else
  cat "$D/events.json"
fi
