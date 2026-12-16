#!/bin/sh
set -e

# index.html is baked in as a template and copied as is (no substitution)
cp /usr/share/nginx/html/index.html.template /usr/share/nginx/html/index.html

cat > /usr/share/nginx/html/runtime-config.js <<RUNTIME_EOF
window.AGRI_CONFIG = {
    primaryCollectionPrefix: "${PRIMARY_COLLECTION_PREFIX:-bdppad}",
    mapCenter: [${MAP_CENTER_LAT:-46.8139}, ${MAP_CENTER_LON:--71.2080}],
    mapZoom: ${MAP_ZOOM:-6}
};
RUNTIME_EOF

# Generate full nginx server block (single-quoted heredoc prevents shell expansion of $host etc.)
cat > /etc/nginx/conf.d/default.conf << 'NGINX_EOF'
limit_conn_zone $server_name zone=chatbot_conn:1m;

# Original request scheme: the value Caddy forwarded, or this server's own
# scheme when the request arrived directly.
map $http_x_forwarded_proto $forwarded_proto {
    default $http_x_forwarded_proto;
    ""      $scheme;
}

server {
    listen 8080;
    listen [::]:8080;
    server_name localhost;
    # Behind Caddy, an absolute redirect would carry http:// and port 8080.
    absolute_redirect off;
    resolver 127.0.0.11 valid=5s ipv6=off;
    root /usr/share/nginx/html;
    client_header_timeout 10s;
    client_body_timeout   15s;
    limit_conn_status     503;

    gzip on;
    gzip_types text/html text/css application/javascript application/json;

    # ── Home pages ────────────────────────────────────────
    location = /           { try_files /map.html =404; }
    location = /map.html   { try_files /map.html =404; }
    location = /services   { try_files /index.html =404; }
    location = /data       { try_files /data.html =404; }
    location = /report-bug { try_files /report-bug.html =404; }
    location = /about      { try_files /about.html =404; }

    location /js/ {
        add_header Cache-Control "no-cache, must-revalidate";
    }

    # ── STAC Browser ──────────────────────────────────────
    # stac-browser itself serves under /stac/ (SB_pathPrefix), so the URI is
    # forwarded unchanged. Hash routing (set in browser_config.js) prevents
    # nginx from receiving STAC Browser's internal route paths.
    location /stac/ {
        proxy_pass http://stac-browser:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header Accept-Encoding "";
        sub_filter_once off;
        sub_filter '<body>' '<body><script src="/sdss-nav.js"></script>';
    }

    # ── Chatbot frontend ──────────────────────────────────
    # Vite build uses relative asset paths (./assets/) so no sub_filter needed
    # for JS/CSS. Only /favicon.svg and /env-config.js are absolute in index.html.
    location /chatbot/ {
        proxy_pass http://chatbot-frontend:3001/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header Accept-Encoding "";
        sub_filter_once off;
        sub_filter 'href="/favicon.svg"'  'href="/chatbot/favicon.svg"';
        sub_filter 'src="/env-config.js"' 'src="/chatbot/env-config.js"';
        sub_filter '<head>'               '<head><script src="/js/chatbot-bridge.js"></script>';
        sub_filter '<body>' '<body><script src="/sdss-nav.js"></script>';
        proxy_hide_header X-Frame-Options;
        add_header X-Frame-Options SAMEORIGIN;
    }
    location /chatbot/assets/     { proxy_pass http://chatbot-frontend:3001/assets/; }
    location /chatbot/favicon.svg { proxy_pass http://chatbot-frontend:3001/favicon.svg; }
    location /chatbot/env-config.js { proxy_pass http://chatbot-frontend:3001/env-config.js; }
    location /chatbot/images/     { proxy_pass http://chatbot-frontend:3001/images/; }
    location /chatbot/maps-config.json {
        proxy_pass http://chatbot-frontend:3001/maps-config.json;
    }
    location /chatbot/pc_collections_metadata.json {
        proxy_pass http://chatbot-frontend:3001/pc_collections_metadata.json;
    }

    # ── Chatbot API routes ────────────────────────────────
    # The React SPA uses window.location.origin as its Axios base URL, so API
    # calls from /chatbot/ arrive at home nginx as root-relative paths.
    # The backend surface is /api/*, /sdss/* and three root-level JSON
    # documents (checked against its OpenAPI schema). Paths outside that set
    # are not proxied at all, so a bogus request is refused here instead of
    # being handed a 600s slot to reach a 404.

    # Static JSON documents — no LLM work, so no long timeout.
    location ~ ^/(pc_collections_metadata|pc_rendering_config|stac_collections)\.json$ {
        proxy_pass http://chatbot-backend:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 30s;
    }

    location ~ ^/api(/|$) {
        limit_conn chatbot_conn 24;
        proxy_pass http://chatbot-backend:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        # CPU-only local Ollama can take >120s for a single completion, and
        # one chat turn can chain several completions in the agent's tool
        # loop (observed ~325s total across 3 completions in production, on
        # top of process/STAC lookups) — 300s was sized for one completion
        # and isn't enough headroom for the full loop.
        # Concurrency is bounded by the Caddy chatbot_* zones and by
        # OLLAMA_NUM_PARALLEL / OLLAMA_MAX_QUEUE, not by this timeout.
        proxy_read_timeout 600s;
    }

    # ── SDSS spatial process routes ────────────────────────────
    location /sdss/ {
        limit_conn chatbot_conn 24;
        proxy_pass http://chatbot-backend:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 600s;
    }

    # ── Local Agri-SDSS API proxies (used by chatbot-bridge.js) ────────────────
    # Read-only in public: stac-api runs the Transactions extension with no auth,
    # for gis-pipeline and process-api, which publish on the internal URL.
    # stac-api, vector-api and raster-api send their own CORS headers: an
    # add_header Access-Control-Allow-Origin here duplicates them and browsers
    # then reject the response.
    location /stac-api/ {
        limit_except GET OPTIONS { deny all; }
        proxy_pass http://stac-api:8080/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $forwarded_proto;
    }
    # POST /search is a read (CQL2 filters in the body), used by STAC Browser.
    location = /stac-api/search {
        limit_except GET POST OPTIONS { deny all; }
        proxy_pass http://stac-api:8080/search;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $forwarded_proto;
    }
    # Internal only: gis-pipeline and build_duckdb_spatial_index.py call it on
    # http://vector-api:8083. Regex locations win over the /vector-api/ prefix.
    location ~ ^/vector-api/parquet/collections/[^/]+/invalidate/?$ {
        return 403;
    }
    location /vector-api/ {
        proxy_pass http://vector-api:8080/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $forwarded_proto;
        proxy_set_header Accept-Encoding "";
        # vector-api runs without root_path, so its slash redirects omit the prefix.
        proxy_redirect ~^(?:https?://[^/]+)?/(?!vector-api(?:/|$))(.*)$ /vector-api/$1;
        proxy_read_timeout 120s;
        sub_filter_once off;
        sub_filter_types text/html;
        sub_filter "url: '/postgis/api'" "url: '/vector-api/postgis/api'";
    }
    location /raster-api/ {
        proxy_pass http://raster-api:8080/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $forwarded_proto;
    }
    location /process-api/ {
        proxy_pass http://process-api:5000/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $forwarded_proto;
        add_header Access-Control-Allow-Origin * always;
        proxy_read_timeout 630s;
    }
    # A job id is the only key to its inputs and results: never list or dismiss jobs publicly.
    location = /process-api/jobs {
        add_header Access-Control-Allow-Origin * always;
        return 404;
    }
    location = /process-api/jobs/ {
        add_header Access-Control-Allow-Origin * always;
        return 404;
    }
    location /process-api/jobs/ {
        if ($request_method !~ ^(GET|HEAD|OPTIONS)$) {
            return 405;
        }
        proxy_pass http://process-api:5000/jobs/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $forwarded_proto;
        add_header Access-Control-Allow-Origin * always;
        proxy_read_timeout 30s;
    }
    # ── Agriculture Canada AAC identify proxy ───────────────────────────────────
    # ArcGIS reflects the request Origin; hide it so only nginx's * is sent.
    # agriculture.canada.ca resets resumed TLS sessions, so every request
    # after the first would answer 502 with session reuse on.
    location /aac-identify/ {
        proxy_pass https://agriculture.canada.ca/imagery-images/rest/services/;
        proxy_set_header Host agriculture.canada.ca;
        proxy_ssl_server_name on;
        proxy_ssl_session_reuse off;
        proxy_hide_header Access-Control-Allow-Origin;
        add_header Access-Control-Allow-Origin * always;
        proxy_connect_timeout 10s;
        proxy_read_timeout 30s;
        proxy_next_upstream off;
    }

    # Serve nav-inject.js at a stable path that STAC's sub_filter won't rewrite.
    location = /sdss-nav.js {
        alias /usr/share/nginx/html/js/nav-inject.js;
        add_header Cache-Control "no-cache, must-revalidate";
    }

    # ── COG downloads ─────────────────────────────────────────────────────────
    # Serves the raster files referenced by STAC asset hrefs
    location ~ ^/cog/[^/]+\.tiff?$ {
        root /usr/share/nginx;
        add_header Access-Control-Allow-Origin * always;
        add_header Cache-Control "public, max-age=0, must-revalidate";
        limit_rate_after 16m;
        limit_rate       6m;
    }

    location / { try_files $uri $uri/ =404; }

    error_page 500 502 503 504 /50x.html;
    location = /50x.html { root /usr/share/nginx/html; }
}
NGINX_EOF

# Patch ports that could not be expanded inside the single-quoted heredoc
sed -i "s|proxy_pass http://stac-api:8080/|proxy_pass http://stac-api:${STAC_API_PORT}/|g" /etc/nginx/conf.d/default.conf
sed -i "s|proxy_pass http://vector-api:8080/|proxy_pass http://vector-api:${VECTOR_API_PORT}/|g" /etc/nginx/conf.d/default.conf
sed -i "s|proxy_pass http://raster-api:8080/|proxy_pass http://raster-api:${RASTER_API_PORT}/|g" /etc/nginx/conf.d/default.conf

# Config-only mode for `make lint-nginx`: parse what this script just generated
# and exit, instead of serving. nginx renders its config at container start, so
# a bad directive would otherwise surface on deploy rather than in CI.
if [ "${1:-}" = "validate" ]; then
    exec nginx -t
fi

exec nginx -g 'daemon off;'
