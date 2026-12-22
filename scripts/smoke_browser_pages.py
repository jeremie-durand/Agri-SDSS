#!/usr/bin/env python3
"""Smoke-check the HTML pages and CORS headers the APIs serve through home nginx.

Each service's own tests call it without the proxy, so they cannot see defects
that only appear once home and Caddy sit in front of it. For every page below,
this script asserts that:

1. the response carries at most one Access-Control-Allow-Origin header;
2. every same-origin link stays under the page's public prefix;
3. every external script and stylesheet origin is allowed by the CSP that
   caddy/Caddyfile sets on API paths;
4. every same-origin, non-templated link of each API landing page answers 200;
5. every slash redirect, requested with Caddy's X-Forwarded-Proto: https,
   stays on the public HTTPS origin, under the page's prefix, and lands on a 200;
6. every OpenAPI spec an API docs page loads answers 200 with JSON whose
   ``paths`` is not empty, so Swagger UI and ReDoc never show an empty page;
7. write requests answer 403: every write operation the live stac-api OpenAPI
   lists (``/stac-api/api``, path parameters filled in), slash and encoded
   variants of the stac-api paths, and vector-api's Parquet ``/invalidate``.
   Publishers and gis-pipeline use the internal URL. An unreadable spec, or
   one that lists no write operation, fails rather than probing nothing;
8. the public POST routes, ``POST /stac-api/search`` included, still reach
   their API through home, so the 403 rules above stay narrow.

Run it with ``make smoke-browser-pages``. It exits 1 and prints one line per
failure when any check fails. Standard library only, so it runs in a bare
python image on eoapi-network.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

BASE_URL: str = os.environ.get("SMOKE_BASE_URL", "http://home:8080").rstrip("/")
PUBLIC_HOST: str = os.environ.get("SMOKE_PUBLIC_HOST", "localhost")
CADDYFILE: str = os.environ.get("SMOKE_CADDYFILE", "/caddy/Caddyfile")
ORIGIN: str = "https://smoke.example"
TIMEOUT_SECONDS: int = 60

HTML_PAGES: list[str] = [
    "/stac-api/api.html",
    "/vector-api/docs",
    "/vector-api/redoc",
    "/vector-api/postgis/",
    "/vector-api/postgis/collections",
    "/vector-api/postgis/api.html",
    "/vector-api/parquet/api.html",
    "/raster-api/",
    "/raster-api/api.html",
    "/raster-api/cog/viewer",
    "/process-api/",
    "/process-api/processes",
]

CORS_ONLY_PAGES: list[str] = [
    "/stac-api/collections",
    "/process-api/processes?f=json",
]

LANDING_PAGES: list[str] = [
    "/stac-api/",
    "/vector-api/",
    "/vector-api/parquet",
    "/vector-api/postgis/?f=json",
    "/raster-api/",
    "/process-api/?f=json",
]

REDIRECT_PAGES: list[str] = [
    "/stac-api",
    "/stac-api/collections/",
    "/vector-api",
    "/vector-api/postgis",
    "/vector-api/postgis/collections/",
    "/vector-api/parquet/",
    "/raster-api",
    "/raster-api/tileMatrixSets/",
    "/process-api",
]

OPENAPI_SPECS: list[str] = [
    "/stac-api/api",
    "/vector-api/openapi.json",
    "/vector-api/postgis/api",
    "/vector-api/parquet/openapi.json",
    "/raster-api/api",
    "/process-api/openapi?f=json",
]

EXTERNAL_CORS_PAGES: list[str] = [
    "/aac-identify/?f=json",
]

# A missing id and an empty body: if home ever let them through, the API would
# change nothing (stac-api answers 400, 404 or 422; /invalidate of an id with
# nothing cached answers 200 and drops nothing).
PROBE_ID: str = "smoke-read-only-probe"
PUBLIC_WRITES: list[tuple[str, str]] = [
    ("POST", f"/vector-api/parquet/collections/{PROBE_ID}/invalidate"),
]

STAC_PREFIX: str = "/stac-api"
STAC_OPENAPI: str = f"{STAC_PREFIX}/api"
WRITE_METHODS: frozenset[str] = frozenset({"put", "post", "delete", "patch"})
STAC_READ_POSTS: frozenset[tuple[str, str]] = frozenset({("post", "/search")})
PATH_PARAMETER = re.compile(r"\{[^}/]+\}")

# nginx decodes the URI before matching a location, and an exact-match block
# such as ``location = /stac-api/search`` must not catch a trailing slash.
STAC_WRITE_VARIANTS: list[tuple[str, str]] = [
    ("POST", f"{STAC_PREFIX}/collections/"),
    ("POST", f"{STAC_PREFIX}/%63ollections"),
    ("POST", f"{STAC_PREFIX}/search/"),
]

# An empty body changes nothing: vector-api refuses it with 422 before any
# database query, and stac-api runs an empty search (200), so no data is needed.
# Any other status means home stopped passing the POST through, or the route moved.
PUBLIC_POSTS: list[tuple[str, int]] = [
    ("/vector-api/pedo-properties", 422),
    ("/stac-api/search", 200),
]

SKIPPED_SCHEMES: tuple[str, ...] = ("data:", "blob:", "javascript:", "mailto:", "#")

JS_URL_PATTERN = re.compile(r"""(?:\burl|spec-url)\s*[:=]\s*['"]([^'"]+)['"]""")


class _AssetCollector(HTMLParser):
    """Collect link targets, scripts and stylesheets from an HTML page."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.scripts: list[str] = []
        self.stylesheets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        for name in ("href", "src", "action", "spec-url"):
            if values.get(name):
                self.links.append(values[name])
        if tag == "script" and values.get("src"):
            self.scripts.append(values["src"])
        if (
            tag == "link"
            and "stylesheet" in values.get("rel", "").split()
            and values.get("href")
        ):
            self.stylesheets.append(values["href"])


def fetch(path: str, accept: str) -> tuple[int, list[str], str, str]:
    """GET a path through home and return status, ACAO values, type and body."""
    request = urllib.request.Request(
        f"{BASE_URL}{path}",
        headers={"Accept": accept, "Origin": ORIGIN, "User-Agent": "smoke-browser"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8", "replace")
            return (
                response.status,
                response.headers.get_all("Access-Control-Allow-Origin") or [],
                response.headers.get("Content-Type", ""),
                body,
            )
    except urllib.error.HTTPError as exc:
        return (
            exc.code,
            exc.headers.get_all("Access-Control-Allow-Origin") or [],
            exc.headers.get("Content-Type", ""),
            "",
        )
    except urllib.error.URLError as exc:
        print(f"note: {path}: {exc.reason}", flush=True)
        return 0, [], "", ""
    except (OSError, http.client.HTTPException) as exc:
        print(f"note: {path}: no response ({exc!r})", flush=True)
        return 0, [], "", ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface redirects as HTTPError so their Location can be inspected."""

    def redirect_request(self, *args, **kwargs) -> None:
        return None


def redirect_location(path: str) -> tuple[int, str]:
    """GET a path through home, as Caddy forwards it, without following redirects."""
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(
        f"{BASE_URL}{path}",
        headers={"User-Agent": "smoke-browser", "X-Forwarded-Proto": "https"},
    )
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, ""
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Location", "")
    except urllib.error.URLError as exc:
        print(f"note: {path}: {exc.reason}", flush=True)
        return 0, ""
    except (OSError, http.client.HTTPException) as exc:
        print(f"note: {path}: no response ({exc!r})", flush=True)
        return 0, ""


def write_status(method: str, path: str) -> int:
    """Send method to path, with body {} unless DELETE; 0 if unreachable."""
    request = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=None if method == "DELETE" else b"{}",
        method=method,
        headers={"Content-Type": "application/json", "User-Agent": "smoke-browser"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except urllib.error.URLError as exc:
        print(f"note: {method} {path}: {exc.reason}", flush=True)
        status = 0
    except (OSError, http.client.HTTPException) as exc:
        print(f"note: {method} {path}: no response ({exc!r})", flush=True)
        status = 0
    return status


def check_read_only(method: str, path: str) -> list[str]:
    """Report a write request that home does not refuse with 403."""
    status = write_status(method, path)
    if status != 403:
        return [f"{method} {path}: expected 403 on the public path, got HTTP {status}"]
    return []


def stac_write_probes(spec: dict) -> list[tuple[str, str]]:
    """Public write probes for every stac-api write operation the spec lists.

    ``POST /search`` is a read and stays open. Path parameters get a probe id
    that does not exist, so a request that home let through would change
    nothing.
    """
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        return []
    probes: list[tuple[str, str]] = []
    for path, operations in sorted(paths.items()):
        if not isinstance(operations, dict):
            continue
        for method in sorted(operations):
            if method not in WRITE_METHODS or (method, path) in STAC_READ_POSTS:
                continue
            filled = PATH_PARAMETER.sub(PROBE_ID, path)
            probes.append((method.upper(), f"{STAC_PREFIX}{filled}"))
    return probes


def stac_read_only_probes() -> tuple[list[tuple[str, str]], list[str]]:
    """Probes from the live stac-api spec, or a failure when there are none."""
    status, _, _, body = fetch(STAC_OPENAPI, "application/json")
    if status != 200:
        return [], [f"{STAC_OPENAPI}: HTTP {status}, no stac-api write probe built"]
    try:
        spec = json.loads(body)
    except ValueError:
        return [], [f"{STAC_OPENAPI}: not JSON, no stac-api write probe built"]
    probes = stac_write_probes(spec) if isinstance(spec, dict) else []
    if not probes:
        return [], [f"{STAC_OPENAPI}: lists no write operation to probe"]
    return probes + STAC_WRITE_VARIANTS, []


def check_public_post(path: str, expected: int) -> list[str]:
    """Report a public POST route that home no longer passes to its API."""
    status = write_status("POST", path)
    if status != expected:
        return [f"POST {path}: expected HTTP {expected} from the API, got {status}"]
    return []


def check_redirect(path: str) -> list[str]:
    """Report a redirect that leaves the origin or prefix, or lands on an error.

    A relative Location is resolved by the browser against the public origin;
    an absolute one must name that origin itself, not home's internal port, and
    keep https: an http:// one means the service ignored X-Forwarded-Proto
    (FORWARDED_ALLOW_IPS unset) and the browser would leave HTTPS.
    """
    status, location = redirect_location(path)
    if status not in (301, 302, 307, 308):
        return [f"{path}: expected a redirect, got HTTP {status}"]
    target = urlparse(location)
    if target.scheme and target.scheme != "https":
        return [f"{path}: redirects to {target.scheme}:// behind HTTPS: {location}"]
    if target.netloc and target.netloc not in self_hosts():
        return [f"{path}: redirects off the public origin to {location}"]
    prefix = f"/{path.strip('/').split('/')[0]}"
    if not under_prefix(target.path, prefix):
        return [f"{path}: redirects outside {prefix} to {location}"]
    landing = f"{target.path}?{target.query}" if target.query else target.path
    landed = fetch(landing, "application/json")[0]
    if landed != 200:
        return [f"{path}: redirect target {landing} -> HTTP {landed}"]
    return []


def api_csp(caddyfile_text: str) -> dict[str, list[str]]:
    """Return the CSP directives Caddy applies to API paths.

    A ``header @api_pages`` block wins; otherwise the first unmatched
    Content-Security-Policy applies to every path, API paths included.
    """
    scoped = re.search(
        r'header\s+@api_pages\s*\{[^}]*?Content-Security-Policy\s+"([^"]+)"',
        caddyfile_text,
    )
    policy = scoped or re.search(r'Content-Security-Policy\s+"([^"]+)"', caddyfile_text)
    if policy is None:
        raise SystemExit(f"No Content-Security-Policy found in {CADDYFILE}")
    directives: dict[str, list[str]] = {}
    for part in policy.group(1).split(";"):
        tokens = part.split()
        if tokens:
            directives[tokens[0]] = tokens[1:]
    return directives


def self_hosts() -> set[str]:
    """Hostnames that are the platform itself: home internally, HOST_URL publicly.

    Services build absolute URLs from either the forwarded Host (home) or the
    configured public origin (pygeoapi), and both are 'self' to a browser.
    """
    return {urlparse(BASE_URL).hostname or "", PUBLIC_HOST}


def csp_allows(directives: dict[str, list[str]], directive: str, url: str) -> bool:
    """Whether a CSP directive (or default-src) allows loading ``url``."""
    sources = directives.get(directive, directives.get("default-src", []))
    parsed = urlparse(url)
    if "*" in sources or f"{parsed.scheme}:" in sources:
        return True
    if parsed.hostname in self_hosts():
        return "'self'" in sources
    return f"{parsed.scheme}://{parsed.netloc}" in sources


def under_prefix(path: str, prefix: str) -> bool:
    """Whether a URL path sits under a public prefix such as ``/vector-api``."""
    return path == prefix or path.startswith(f"{prefix}/")


def check_cors(path: str, values: list[str]) -> list[str]:
    """Report a response carrying several Access-Control-Allow-Origin values."""
    if len(values) > 1:
        return [f"{path}: {len(values)} Access-Control-Allow-Origin values {values}"]
    return []


def same_origin_urls(page_url: str, body: str, collector: _AssetCollector) -> set[str]:
    """Absolute same-origin URLs referenced by the page, attributes and inline JS."""
    hosts = self_hosts()
    host_alternatives = "|".join(re.escape(host) for host in sorted(hosts))
    absolute_pattern = re.compile(
        rf"""["'](https?://(?:{host_alternatives})(?::\d+)?/[^"'\s]*)["']"""
    )
    candidates = collector.links + JS_URL_PATTERN.findall(body)
    candidates += absolute_pattern.findall(body)
    urls: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate.startswith(SKIPPED_SCHEMES):
            continue
        resolved = urlparse(urljoin(page_url, candidate))
        if resolved.hostname in hosts:
            urls.add(resolved.path)
    return urls


def check_html_page(
    path: str, html_url: str, body: str, directives: dict[str, list[str]]
) -> list[str]:
    """Report links outside the public prefix and assets the CSP blocks."""
    prefix = f"/{path.strip('/').split('/')[0]}"
    collector = _AssetCollector()
    collector.feed(body)
    failures: list[str] = []
    outside = sorted(
        url
        for url in same_origin_urls(html_url, body, collector)
        if not under_prefix(url, prefix)
    )
    if outside:
        shown = ", ".join(outside[:5])
        more = f" (+{len(outside) - 5} more)" if len(outside) > 5 else ""
        failures.append(f"{path}: links outside {prefix}: {shown}{more}")
    for kind, directive, assets in (
        ("script", "script-src", collector.scripts),
        ("stylesheet", "style-src", collector.stylesheets),
    ):
        for asset in sorted(set(assets)):
            absolute = urljoin(html_url, asset)
            if not csp_allows(directives, directive, absolute):
                failures.append(f"{path}: CSP {directive} blocks {kind} {absolute}")
    return failures


def check_landing_links(path: str, body: str) -> list[str]:
    """Report same-origin, non-templated landing links that do not answer 200."""
    try:
        document = json.loads(body)
    except ValueError:
        return [f"{path}: landing page is not JSON"]
    if not isinstance(document, dict):
        return [f"{path}: landing page is not a JSON object"]
    links = document.get("links", [])
    failures: list[str] = []
    for link in links:
        href = link.get("href", "")
        if not href or "{" in href:
            continue
        resolved = urlparse(urljoin(f"{BASE_URL}{path}", href))
        if resolved.hostname not in self_hosts():
            continue
        target = (
            f"{resolved.path}?{resolved.query}" if resolved.query else resolved.path
        )
        status, _, content_type, _ = fetch(target, "application/json")
        if (
            status == 404
            and "json" in content_type
            and _is_empty_catalog_queryables(target)
        ):
            print(f"note: {target} 404 on an empty STAC catalog, not checked")
            continue
        if status != 200:
            failures.append(f"{path}: rel={link.get('rel')} {target} -> HTTP {status}")
    return failures


def check_openapi_spec(path: str) -> list[str]:
    """Report a spec that is missing, is not JSON, or documents no path."""
    status, _, _, body = fetch(path, "application/json")
    if status != 200:
        return [f"{path}: HTTP {status}"]
    try:
        spec = json.loads(body)
    except ValueError:
        return [f"{path}: not JSON"]
    paths = spec.get("paths") if isinstance(spec, dict) else None
    if not isinstance(paths, dict) or not paths:
        return [f"{path}: no paths"]
    return []


def _is_empty_catalog_queryables(target: str) -> bool:
    """stac-fastapi-pgstac answers /queryables 404 while no collection exists.

    The caller also requires a JSON body, so an nginx 404 page still fails.
    """
    return target == "/stac-api/queryables" and stac_catalog_is_empty()


def first_collection_items_page() -> str | None:
    """Items page of the first listed PostGIS collection.

    TIPG_DB_FUNCTIONS=[] keeps SQL functions out of the catalog (#277), so
    every listed collection serves items; main() reports any error it gives.
    """
    status, _, _, body = fetch(
        "/vector-api/postgis/collections?f=json&limit=1", "application/json"
    )
    if status != 200:
        return None
    try:
        collections = json.loads(body).get("collections", [])
    except (ValueError, AttributeError):
        return None
    if not collections:
        return None
    collection_id = quote(collections[0]["id"], safe="")
    return f"/vector-api/postgis/collections/{collection_id}/items?limit=5"


def stac_catalog_is_empty() -> bool:
    """Whether stac-api holds no collection, as in CI's fresh database."""
    status, _, _, body = fetch("/stac-api/collections", "application/json")
    try:
        return status == 200 and not json.loads(body).get("collections")
    except (ValueError, AttributeError):
        return False


def html_pages() -> list[str]:
    """HTML_PAGES, plus one items page when a PostGIS collection is listed."""
    items_page = first_collection_items_page()
    if items_page:
        return [*HTML_PAGES, items_page]
    print("note: no PostGIS collection listed, items page not checked", flush=True)
    return list(HTML_PAGES)


def check_html_pages(pages: list[str], directives: dict[str, list[str]]) -> list[str]:
    """Failures of the HTML pages: status, CORS, content type, links and CSP."""
    failures: list[str] = []
    for path in pages:
        status, acao, content_type, body = fetch(path, "text/html")
        if status != 200:
            failures.append(f"{path}: HTTP {status}")
            continue
        failures += check_cors(path, acao)
        if "html" not in content_type:
            failures.append(f"{path}: expected HTML, got {content_type!r}")
            continue
        failures += check_html_page(path, f"{BASE_URL}{path}", body, directives)
    return failures


def check_json_pages() -> list[str]:
    """Failures of the CORS-only pages, then of the landing pages and their links."""
    failures: list[str] = []
    for path in CORS_ONLY_PAGES + LANDING_PAGES:
        status, acao, _, body = fetch(path, "application/json")
        if status != 200:
            failures.append(f"{path}: HTTP {status}")
            continue
        failures += check_cors(path, acao)
        if path in LANDING_PAGES:
            failures += check_landing_links(path, body)
    return failures


def check_external_pages() -> list[str]:
    """CORS failures of the proxied external APIs; one that is down is only noted."""
    failures: list[str] = []
    for path in EXTERNAL_CORS_PAGES:
        status, acao, _, _ = fetch(path, "application/json")
        if status != 200:
            print(f"note: {path} upstream got HTTP {status}, not checked", flush=True)
            continue
        failures += check_cors(path, acao)
    return failures


def report(failures: list[str], checked: int) -> int:
    """Print the failures and the URL count, and return the process exit code."""
    for failure in failures:
        print(f"✗ {failure}", flush=True)
    if failures:
        print(f"{len(failures)} failure(s) across {checked} URLs", flush=True)
        return 1
    print(f"✓ {checked} URLs passed", flush=True)
    return 0


def main() -> int:
    """Run every check and return the process exit code."""
    directives = api_csp(Path(CADDYFILE).read_text(encoding="utf-8"))
    pages = html_pages()

    failures = check_html_pages(pages, directives)
    failures += check_json_pages()
    for path in REDIRECT_PAGES:
        failures += check_redirect(path)
    for path in OPENAPI_SPECS:
        failures += check_openapi_spec(path)
    failures += check_external_pages()

    stac_probes, stac_failures = stac_read_only_probes()
    failures += stac_failures
    write_probes = PUBLIC_WRITES + stac_probes
    for method, path in write_probes:
        failures += check_read_only(method, path)
    for path, expected in PUBLIC_POSTS:
        failures += check_public_post(path, expected)

    checked = sum(
        len(urls)
        for urls in (
            pages,
            CORS_ONLY_PAGES,
            LANDING_PAGES,
            REDIRECT_PAGES,
            OPENAPI_SPECS,
            EXTERNAL_CORS_PAGES,
            write_probes,
            PUBLIC_POSTS,
        )
    )
    return report(failures, checked)


if __name__ == "__main__":
    sys.exit(main())
