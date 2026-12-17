# Optional include inside the same CRM HTTPS server as the OA task lookup.
location = /integration/v1/metrics/sales_net {
    if ($request_method != GET) { return 405; }
    proxy_pass http://127.0.0.1:8010;
    proxy_cache off;
}
location ^~ /integration/v1/commercial-fulfillments/ {
    if ($uri !~ ^/integration/v1/commercial-fulfillments/[0-9]+$) { return 404; }
    if ($request_method != GET) { return 405; }
    proxy_pass http://127.0.0.1:8010;
    proxy_cache off;
}
location ^~ /integration/v1/quote-comparisons/ {
    if ($uri !~ ^/integration/v1/quote-comparisons/[A-Za-z0-9][A-Za-z0-9._-]*$) { return 404; }
    if ($request_method != GET) { return 405; }
    proxy_pass http://127.0.0.1:8010;
    proxy_cache off;
}
