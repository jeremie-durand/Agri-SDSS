# process-api Execution Model

How process-api runs a process, synchronously or as an async job, and how it
shapes pygeoapi's answers. The [Rules](#rules) come first; the sections after
them hold the detail behind each one. The
[process-api guide](../CLAUDE.md#execution-model) keeps the few that every
change must respect.

## Rules

- Set the manager (`processes.jobs.manager.AgriJobManager`) under
  `server.manager` in `pygeoapi-config.yaml`, always instead of a top-level
  `manager:` block: pygeoapi ignores that block
  ([job manager](#job-manager)).
- **Sync** runs (no `Prefer: respond-async`, or no `async-execute`) behave as
  under pygeoapi's `Dummy` manager and write no job row, so they must keep
  working without the database unless the process itself reads PostGIS
  ([sync execution](#sync-execution)).
- **Async** runs queue an `accepted` row and answer `201` plus `Location`;
  `process-worker` runs them, so without a running worker they stay
  `accepted`. Declare `async-execute` in `jobControlOptions` only for JSON
  outputs: async results are stored as `jsonb` in the job row
  ([async execution](#async-execution),
  [process worker](#process-worker)).
- All job SQL lives in `processes/jobs/store.py`. Set `started` at
  submission: `/jobs` sorts on it
  ([job store](#job-store)).
- pygeoapi serves `jobControlOptions` from `manager.is_async` and adds
  `Location` to every answer; `processes/jobs/http.py` corrects both and
  hides job-list links. Keep it installed in `wsgi.py`, or every process
  advertises `async-execute` and sync answers link a job that has no
  record
  ([job control options](#job-control-options-and-location)).
- `processes/response_format.py` makes process and job routes default to
  JSON, and `install_html_link_rule` keeps HTML pages linking HTML. Keep both
  wrapped in `wsgi.py` and in `test/job_api.py`, or a browser gets HTML where
  clients expect JSON
  ([response format](#response-format)).
- home nginx answers `404` to the public job list and `405` to any non-read
  method on `/process-api/jobs/…`. Keep both: a job id is a capability link
  ([public job routes](#public-job-routes)).
- gunicorn runs **one sync worker** with a 600 s timeout, so a long *sync*
  execution blocks every other request; callers of the long processes should
  use async. Keep home nginx's `proxy_read_timeout 630s` above gunicorn's
  600 s ([gunicorn and timeouts](#gunicorn-and-timeouts)).
- `start.sh` only substitutes `${HOST_PROTOCOL}` and `${HOST_URL}`; any other
  `${VAR}` in `pygeoapi-config.yaml` stays literal until you add it to the
  `envsubst` list ([config substitution](#config-substitution)).

## Job manager

The pygeoapi manager is `processes.jobs.manager.AgriJobManager`, set under
`server.manager` in `pygeoapi-config.yaml`. pygeoapi ignores a top-level
`manager:` block, so a manager declared there silently falls back to
pygeoapi's default.

## Sync execution

A request without `Prefer: respond-async`, or to a process without
`async-execute`, runs inline in the gunicorn worker exactly as under
pygeoapi's `Dummy` manager: same outputs, failure body (`400`,
`Error executing process: …`) and status.

It writes no job row, so it does not depend on the database, unless the
process itself reads PostGIS: the PostGIS processes, `vegetation-indices`,
`sentinel-fetch`, and `eodag-search` given a `polygon` or `farm_id`, whose
BDPPAD parcel check fails closed without it.

## Async execution

`Prefer: respond-async` is honoured on `sentinel-fetch`, `lidar-fetch`,
`lidar-flowpath`, `som-predict-soil`, `eodag-search`, `vegetation-indices`
and `pavics-indicators`. The row is queued as `accepted` with the inputs and
the request locale. The answer is `201` plus `Location`, and `process-worker`
runs the job (see `processes/jobs/`).

A process declares `async-execute` in its `jobControlOptions` only if its
outputs are JSON: async results are stored as `jsonb` in the job row.

## Process worker

`process-worker` (`processes/worker.py`, same image) claims one job at a time,
holds the job's advisory lock and runs it in a `spawn` child, which writes the
result. The parent fails the job when the child crashes, passes
`PROCESS_JOB_TIMEOUT_SECONDS` or is stopped by SIGTERM, and periodically
sweeps orphaned jobs and purges old ones.

It reads the processes from the same `pygeoapi-config.yaml`. The jobs table is
its `server.manager.connection.table` when set, else `PROCESS_JOBS_TABLE`, for
the manager, the worker and the boot step alike (`jobs/schema.py:jobs_table`).
Scale it with replicas; without a running worker, async jobs stay `accepted`.

## Job store

All job SQL lives in `processes/jobs/store.py`. Job rows are timestamped in
pygeoapi's format; `/jobs` sorts on `started`, so it is set at submission.

## Job control options and Location

pygeoapi builds every served `jobControlOptions` from `manager.is_async`, not
from the metadata, and adds `Location` to every execution answer.
`processes/jobs/http.py`, installed on pygeoapi's Flask app in `wsgi.py`:

- restores each process's declared options;
- drops `Location` from non-`201` answers;
- removes job-list links from the landing page (JSON and HTML) and from JSON
  process descriptions; HTML process pages keep pygeoapi's.

pygeoapi's responses reach it without a mimetype, so it tries the body as JSON
first.

## Response format

pygeoapi picks the format from `f`, then from `Accept`, so a browser would get
HTML. `processes/response_format.py`, wrapped in `wsgi.py` and in the test app
of `test/job_api.py`, adds `f=json` to requests without an `f` parameter on
`/processes/{id}`, `/processes/{id}/execution`, `/jobs/{id}` and
`/jobs/{id}/results`.

The landing page, the process list and `/openapi` keep pygeoapi's negotiation,
so a browser still gets their HTML pages. pygeoapi's templates link the JSON
routes without `f`, so `install_html_link_rule` (same module, installed next
to the job rules) adds `f=html` to such links in every HTML answer, and
browsing stays HTML.

## Public job routes

home nginx answers `404` to the public job list and `405` to any non-read
method on `/process-api/jobs/…`. A job id is a capability link: it is the only
key to a job's inputs and results.

## Gunicorn and timeouts

gunicorn runs **one sync worker** (compose sets neither `WEB_CONCURRENCY` nor
`GUNICORN_TIMEOUT`), with a 600 s timeout. A long *sync* execution therefore
blocks every other request, so callers of the long processes should use async.

Timeouts line up: gunicorn 600 s → home nginx `proxy_read_timeout 630s`.
Caddy rate-limits `POST …/execution` (see `caddy/Caddyfile`).

## Config substitution

`start.sh` only substitutes `${HOST_PROTOCOL}` and `${HOST_URL}` in the
config. Any other `${VAR}` in `pygeoapi-config.yaml` stays literal; add a new
variable to the `envsubst` list if it must be resolved.
