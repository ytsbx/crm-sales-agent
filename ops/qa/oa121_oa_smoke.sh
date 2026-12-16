#!/usr/bin/env bash
set -eu -o pipefail
cd "$(dirname "$0")/../.."
oa="$PWD/../OA/tongxu-workplace"
D=$(mktemp -d /tmp/oa-crm-smoke.XXXXXX)
git -C "$oa" archive 4aceaa8 backend | tar -x -C "$D"
cp ops/qa/oa121_replay.py docs/oa-v121/{04-samples/09-task-events.json,source.example.json} "$D/backend/tests/"
initdb -D "$D/pg" -U oa_local -A trust --encoding=UTF8 --locale=C >/dev/null
pg_ctl -D "$D/pg" -l "$D/log" -o "-c listen_addresses='' -k $D" -w start
trap 'pg_ctl -D "$D/pg" -m fast -w stop' EXIT
cd "$D/backend"
cat >config/isolated.py <<'PY'
from .test_settings import *
DATABASES = {'default': {'ENGINE':'django.db.backends.postgresql','HOST':str(BASE_DIR.parent),
                         'NAME':'postgres','USER':'oa_local','TEST':{'NAME':'test_oa_replay'}}}
CELERY_BROKER_URL = 'memory://'
PY
env -i PATH=/usr/bin:/bin PYTHONPATH="${OA_TEST_DEPS:-}" DJANGO_SETTINGS_MODULE=config.isolated "$oa/.venv/bin/python" manage.py test tests.oa121_replay tests.test_connectors tests.test_crm_oidc_entry tests.test_sso tests.test_crm_integration --noinput
