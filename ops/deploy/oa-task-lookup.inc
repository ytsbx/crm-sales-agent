# Include inside the CRM HTTPS server. Upstream is the CRM service on this host.
location = /integration/v1/tasks { return 404; }
location ^~ /integration/v1/tasks/ {
    if ($uri !~ ^/integration/v1/tasks/[0-9]+$) { return 404; }
    if ($request_method != GET) { return 405; }
    proxy_pass http://127.0.0.1:8010;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Authorization $http_authorization;
    proxy_cache off;
    add_header Cache-Control "no-store" always;
}
