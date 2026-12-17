#!/usr/bin/env bash
# Fetch OA separately. Only use an archived checkout, never its working tree or database.
set -euo pipefail
cd "$(dirname "$0")/../.."
oa="$PWD/../OA/tongxu-workplace"
export OA_REF="$(git -C "$oa" rev-parse --verify "${OA_REF:-origin/feature/oa-foundation-complete}^{commit}")"
test -n "$OA_REF"
echo "CRM $(git rev-parse HEAD) / OA $OA_REF"
unset CRM_EVENTS
bash ops/qa/oa121_oa_smoke.sh
bash ops/qa/oa121_metric_smoke.sh
