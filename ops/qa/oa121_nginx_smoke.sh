#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
{
cat <<'SH'
set -eu
cat >/tmp/tasks.inc <<'INC'
SH
cat ops/deploy/oa-task-lookup.inc
cat <<'SH'
INC
cat >/tmp/nginx.conf <<'NG'
events {}
http {
  access_log off;
  server {
    listen 127.0.0.1:8010;
    default_type application/json;
    location /integration/v1/tasks/ {
      if ($http_authorization != "Bearer test-fixture") { return 401 '{"code":40101}'; }
      if ($uri = /integration/v1/tasks/72) { return 409 '{}'; }
      if ($uri != /integration/v1/tasks/71) { return 404 '{}'; }
      return 200 '{"task_id":"71"}';
    }
  }
  server {
    listen 127.0.0.1:8080;
    location /api/ { proxy_pass http://127.0.0.1:8010; }
    location / { root /usr/share/nginx/html; try_files $uri /index.html; }
  }
  server {
    listen 127.0.0.1:8081;
    include /tmp/tasks.inc;
    location / { root /usr/share/nginx/html; try_files $uri /index.html; }
  }
}
NG
nginx -t -c /tmp/nginx.conf
nginx -c /tmp/nginx.conf
check() {
  want=$1; shift
  path=$1; shift
  got=$(curl -sS -o /tmp/result -w '%{http_code} %{content_type}' "$@" "http://127.0.0.1:$path")
  echo "$path $got"
  test "$got" = "$want"
}
p=/integration/v1/tasks
check '200 text/html' 8080$p/0
check '401 application/json' 8081$p/0
check '200 application/json' 8081$p/71 -H 'Authorization: Bearer test-fixture'
grep -q '"task_id":"71"' /tmp/result
check '404 application/json' 8081$p/0 -H 'Authorization: Bearer test-fixture'
check '409 application/json' 8081$p/72 -H 'Authorization: Bearer test-fixture'
check '405 text/html' 8081$p/71 -X POST
check '404 text/html' 8081$p/abc
check '200 text/html' 8081/tasks/71
check '200 text/html' 8081/sso/callback
SH
} | docker run --pull=never --rm -i --network none --entrypoint sh nginx:1.25-alpine -s
