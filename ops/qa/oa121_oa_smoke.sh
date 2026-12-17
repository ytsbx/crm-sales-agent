#!/usr/bin/env bash
set -eu -o pipefail
cd "$(dirname "$0")/../.."
oa="$PWD/../OA/tongxu-workplace"
D=$(mktemp -d /tmp/oa-crm-smoke.XXXXXX)
cleanup() {
  if [[ -f "$D/pg/postmaster.pid" ]]; then
    pg_ctl -D "$D/pg" -m fast -w stop || return 1
  fi
  rm -rf -- "${D:?}"
}
trap cleanup EXIT
ref=$(git -C "$oa" rev-parse "${OA_REF:-origin/feature/oa-foundation-complete}^{commit}")
echo "OA $ref"
git -C "$oa" archive "$ref" backend | tar -x -C "$D"
cp ops/qa/oa121_replay.py docs/oa-v121/source.example.json "$D/backend/tests/"
if [[ -n "${CRM_EVENTS:-}" ]]; then
  cp "$CRM_EVENTS" "$D/backend/tests/09-task-events.json"
else
  CRM_EVENTS_OUT="$D/backend/tests/09-task-events.json" bash ops/qa/oa121_pg_smoke.sh
fi
initdb -D "$D/pg" -U oa_local -A trust --encoding=UTF8 --locale=C >/dev/null
pg_ctl -D "$D/pg" -l "$D/log" -o "-c listen_addresses='' -k $D" -w start
cd "$D/backend"
cat >config/isolated.py <<'PY'
from .test_settings import *
DATABASES = {'default': {'ENGINE':'django.db.backends.postgresql','HOST':str(BASE_DIR.parent),
                         'NAME':'postgres','USER':'oa_local','TEST':{'NAME':'test_oa_replay'}}}
CELERY_BROKER_URL = 'memory://'
PY
env -i PATH=/usr/bin:/bin PYTHONPATH="${OA_TEST_DEPS:-}" DJANGO_SETTINGS_MODULE=config.isolated "$oa/.venv/bin/python" manage.py test tests.oa121_replay tests.test_connectors tests.test_crm_oidc_entry tests.test_sso tests.test_crm_integration --noinput
