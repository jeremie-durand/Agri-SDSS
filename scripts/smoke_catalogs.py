#!/usr/bin/env python3
"""Walk every public API catalog through home nginx and open each listed entry.

Each service's CI tests walk their own catalog on fixture data. This script
walks the real catalogs of a running stack, where bugs that depend on the data
show up (#277, #287, #289). For each catalog it asserts that:

1. every PostGIS, Parquet and STAC collection answers ``items?limit=1`` with
   200 and a GeoJSON FeatureCollection;
2. every listed process answers ``/processes/{id}`` with 200 and its own id;
3. the known heavy Parquet requests (HEAVY_PARQUET_CHECKS) answer 200, on
   every run; a collection missing from the stack is skipped;
4. the ``next`` link of a STAC items page stays under ``/stac-api/``, so a
   client outside the Docker network can follow it;
5. every asset href of the first item of each STAC collection starts with the
   public origin (``SMOKE_PUBLIC_ORIGIN``, which ``make smoke-catalogs`` reads
   from home as ``HOST_PROTOCOL://HOST_URL``). A ``file://`` href, a container
   path, an internal service host or ``http://`` behind HTTPS is named as the
   cause. With the variable unset, the STAC walk reports one failure.

Requests run one at a time. The first 502, 503 or 504 stops the walk of that
API, since the service is down and further requests only hit it while it
restarts. Parquet is capped at PARQUET_DEFAULT_CAP collections, evenly spaced
over the list, to keep a routine run short. ``SMOKE_CATALOGS_ALL=1`` walks
them all.

Run it with ``make smoke-catalogs`` (``ALL=1`` for the full walk). It exits 1
and prints one line per failure when any check fails. Standard library only,
so it runs in a bare python image on eoapi-network.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote, urlparse

BASE_URL: str = os.environ.get("SMOKE_BASE_URL", "http://home:8080").rstrip("/")
WALK_ALL: bool = os.environ.get("SMOKE_CATALOGS_ALL") == "1"
PUBLIC_ORIGIN: str = os.environ.get("SMOKE_PUBLIC_ORIGIN", "").rstrip("/")
CONTAINER_DATA_PREFIX: str = "/data/"
TIMEOUT_SECONDS: int = 60
PARQUET_DEFAULT_CAP: int = 25
SERVICE_DOWN_STATUSES: frozenset[int] = frozenset({502, 503, 504})

COLLECTION_CATALOGS: dict[str, str] = {
    "postgis": "/vector-api/postgis/collections",
    "parquet": "/vector-api/parquet/collections",
    "stac": "/stac-api/collections",
}
PROCESS_LIST: str = "/process-api/processes"
PARQUET_COLLECTIONS: str = COLLECTION_CATALOGS["parquet"]
STAC_PREFIX: str = "/stac-api/"

# Known heavy requests on the real data, checked on every run because the
# evenly spaced sample can miss them. Each is (collection id, items query,
# the bug it guards against).
HEAVY_PARQUET_CHECKS: list[tuple[str, str, str]] = [
    ("grhq_hr_06aa_udh", "limit=1", "one 54 MiB polygon; 500 at 512MB (#288)"),
    ("grhq_hr_06ac_udh", "limit=1", "one 53 MiB polygon; 500 at 512MB (#288)"),
    ("grhq_hr_04ac_udh", "limit=1", "46 MiB feature; peaked near 1 GiB (#292)"),
    (
        "grhq_hr_04ac_s_udh",
        "limit=10000",
        "7.2M vertices; page shortened by the 1.5M-vertex budget (#292)",
    ),
    (
        "couverture_pedo_2022",
        "offset=200000&limit=100",
        "deep offset OOM-killed vector-api (#279)",
    ),
]


class ServiceDownError(Exception):
    """An API answered 502/503/504 or dropped the connection: stop walking it."""


class CatalogUnreadableError(Exception):
    """A collection list answered, but not with a readable page of collections."""


def fetch_json(path: str, accept: str = "application/json") -> tuple[int, Any]:
    """GET ``path`` on home; return the status and the decoded JSON body.

    The body is None when it is not JSON, so a 200 with a broken body is
    reported as a failure rather than crashing the walk.
    """
    request = urllib.request.Request(f"{BASE_URL}{path}", headers={"Accept": accept})
    try:
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
    except (OSError, http.client.HTTPException) as exc:
        raise ServiceDownError(f"{path}: no response ({exc!r})") from exc
    if status in SERVICE_DOWN_STATUSES:
        raise ServiceDownError(f"{path}: HTTP {status}")
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def with_query(path: str, query: str) -> str:
    """Append ``query`` to ``path``, which may already carry a query string."""
    return f"{path}{'&' if '?' in path else '?'}{query}"


def next_page(body: dict[str, Any]) -> str | None:
    """Path and query of the ``next`` link, re-rooted on home.

    The href names the public origin, which is not reachable from the
    Docker network, so only its path and query are kept.
    """
    for link in body.get("links", []):
        if link.get("rel") == "next":
            parsed = urlparse(link["href"])
            return f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
    return None


def collection_ids(list_path: str) -> Iterator[str]:
    """Every collection id of a catalog, following ``next`` links."""
    page: str | None = with_query(list_path, "limit=100")
    seen: set[str] = set()
    while page:
        if page in seen:
            raise CatalogUnreadableError(
                f"{page}: next link loops back to a page already read"
            )
        seen.add(page)
        status, body = fetch_json(page)
        if status != 200 or not isinstance(body, dict):
            raise CatalogUnreadableError(
                f"{page}: HTTP {status}, collection list unreadable"
            )
        for collection in body.get("collections", []):
            yield collection["id"]
        page = next_page(body)


def check_items(
    list_path: str, collection_id: str, query: str = "limit=1"
) -> list[str]:
    """Open the first items page as GeoJSON; a STAC ``next`` link keeps the prefix.

    TiPg answers ``Accept: application/json`` with a plain JSON array of rows,
    so items pages ask for ``application/geo+json``.
    """
    path = f"{list_path}/{quote(collection_id, safe='')}/items?{query}"
    status, body = fetch_json(path, "application/geo+json")
    if status != 200:
        return [f"{path}: HTTP {status}"]
    if not isinstance(body, dict) or body.get("type") != "FeatureCollection":
        return [f"{path}: not a FeatureCollection"]
    if not list_path.startswith(STAC_PREFIX):
        return []
    failures: list[str] = []
    next_path = next_page(body)
    if next_path is not None and not next_path.startswith(STAC_PREFIX):
        failures.append(f"{path}: next link {next_path} is outside {STAC_PREFIX}")
    if PUBLIC_ORIGIN:
        failures += item_asset_failures(path, body, PUBLIC_ORIGIN)
    return failures


def asset_href_failure(href: str, origin: str) -> str | None:
    """Why an asset href is not on the public origin, or None when it is.

    Only the scheme, host and path count: a TiTiler preview href on the
    public origin may carry a container path in its ``url`` query.
    """
    if href.startswith(f"{origin}/"):
        return None
    target = urlparse(href)
    public = urlparse(origin)
    if target.scheme == "file":
        return "file:// href, a path on the publishing host"
    if not target.scheme and target.path.startswith(CONTAINER_DATA_PREFIX):
        return "container path, not a URL"
    if (
        target.scheme == "http"
        and public.scheme == "https"
        and target.netloc == public.netloc
    ):
        return "http:// behind HTTPS (FORWARDED_ALLOW_IPS or HOST_PROTOCOL)"
    if target.hostname == public.hostname:
        return f"not on the public origin {origin}"
    if target.hostname == "localhost":
        return "localhost href: the publisher's HOST_URL is unset or wrong"
    if target.hostname and "." not in target.hostname:
        return f"internal service host {target.hostname}"
    return f"not on the public origin {origin}"


def item_asset_failures(path: str, body: dict[str, Any], origin: str) -> list[str]:
    """Report every asset href of the page's first item that is off the origin."""
    features = body.get("features") or []
    if not features or not isinstance(features[0], dict):
        return []
    assets = features[0].get("assets") or {}
    if not isinstance(assets, dict):
        return [f"{path}: assets is not an object"]
    failures: list[str] = []
    for key, asset in sorted(assets.items()):
        href = asset.get("href") if isinstance(asset, dict) else None
        if not isinstance(href, str) or not href:
            failures.append(f"{path}: asset {key}: no href")
            continue
        cause = asset_href_failure(href, origin)
        if cause:
            failures.append(f"{path}: asset {key}: {cause} ({href})")
    return failures


def spread_sample(ids: list[str], cap: int) -> list[str]:
    """``cap`` ids evenly spaced over the whole list, first one included.

    Parquet lists collections by file name, so the first ``cap`` would all
    come from one data family; spacing them out reaches the others.
    """
    if len(ids) <= cap:
        return ids
    return [ids[i * len(ids) // cap] for i in range(cap)]


def walk_collections(name: str, list_path: str, cap: int | None) -> list[str]:
    """Open the items page of every collection, or of ``cap`` spread over them."""
    failures: list[str] = []
    if list_path.startswith(STAC_PREFIX) and not PUBLIC_ORIGIN:
        failures.append(f"{name}: SMOKE_PUBLIC_ORIGIN unset, asset hrefs not checked")
    walked = 0
    last_walked = "(none)"
    try:
        ids = list(collection_ids(list_path))
        if not ids:
            failures.append(f"{name}: {list_path} lists no collections")
        if cap is not None and len(ids) > cap:
            print(f"note: {name}: {cap} of {len(ids)} collections, evenly spaced")
            ids = spread_sample(ids, cap)
        for collection_id in ids:
            failures += check_items(list_path, collection_id)
            walked += 1
            last_walked = collection_id
    except CatalogUnreadableError as exc:
        failures.append(f"{name}: {exc}")
    except ServiceDownError as exc:
        failures.append(f"{name}: service down after {last_walked}: {exc}")
    print(f"{name}: {walked} collections walked, {len(failures)} failures")
    return failures


def check_heavy_parquet() -> list[str]:
    """Run each HEAVY_PARQUET_CHECKS request, skipping collections that answer 404."""
    failures: list[str] = []
    checked = 0
    try:
        for collection_id, query, guards in HEAVY_PARQUET_CHECKS:
            status, _ = fetch_json(
                f"{PARQUET_COLLECTIONS}/{quote(collection_id, safe='')}"
            )
            if status == 404:
                print(f"note: heavy: {collection_id} not on this stack, skipped")
                continue
            checked += 1
            failures += [
                f"{failure} ({guards})"
                for failure in check_items(PARQUET_COLLECTIONS, collection_id, query)
            ]
    except ServiceDownError as exc:
        failures.append(f"heavy: service down: {exc}")
    print(f"heavy: {checked} parquet checks run, {len(failures)} failures")
    return failures


def walk_processes() -> list[str]:
    """Describe every listed process.

    pygeoapi cuts the list at ``limit`` without a ``next`` link, so the walk
    asks for its configured maximum instead of paging.
    """
    failures: list[str] = []
    walked = 0
    last_walked = "(none)"
    try:
        status, body = fetch_json(f"{PROCESS_LIST}?f=json&limit=1000")
        if status != 200 or not isinstance(body, dict):
            return [f"{PROCESS_LIST}: HTTP {status}, process list unreadable"]
        processes = body.get("processes", [])
        if not processes:
            failures.append(f"processes: {PROCESS_LIST} lists no processes")
        for process in processes:
            process_id = process["id"]
            path = f"{PROCESS_LIST}/{quote(process_id, safe='')}?f=json"
            status, description = fetch_json(path)
            if status != 200:
                failures.append(f"{path}: HTTP {status}")
            elif not isinstance(description, dict) or (
                description.get("id") != process_id
            ):
                failures.append(f"{path}: description id is not {process_id!r}")
            walked += 1
            last_walked = process_id
    except ServiceDownError as exc:
        failures.append(f"processes: service down after {last_walked}: {exc}")
    print(f"processes: {walked} processes walked, {len(failures)} failures")
    return failures


def main() -> int:
    """Walk every catalog and return the process exit code."""
    failures: list[str] = []
    for name, list_path in COLLECTION_CATALOGS.items():
        cap = PARQUET_DEFAULT_CAP if name == "parquet" and not WALK_ALL else None
        failures += walk_collections(name, list_path, cap)
    if any(failure.startswith("parquet: service down") for failure in failures):
        print("note: heavy: skipped, vector-api is down")
    else:
        failures += check_heavy_parquet()
    failures += walk_processes()

    for failure in failures:
        print(f"✗ {failure}")
    if failures:
        print(f"{len(failures)} failure(s)")
        return 1
    print("✓ every listed catalog entry opens")
    return 0


if __name__ == "__main__":
    sys.exit(main())
