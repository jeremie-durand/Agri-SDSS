# Adding or Changing a Process

The steps for adding a new process or changing an existing one in process-api.

## Steps

Follow an existing small processor (`msc_observations.py`) end to end:

1. **Input model.** Write a pydantic model in the backend package. Location
   inputs use `LocationValidatorMixin` plus `location_type`, `farm_id`,
   `point`, `bbox` and `polygon`, and go through `resolve_location()`.
2. **Processor.** In `execute()`:
   - validate with the model, and turn `ValidationError` into
     `ProcessorExecuteError(_("Invalid inputs: {errors}"))`;
   - re-raise `ProcessorExecuteError` as is;
   - log any other exception in English, then raise the generic translated
     `_("An unexpected error occurred while running this process.")`.
3. **Metadata.** Put it in `<process>_metadata.py`. Titles and descriptions are
   `{"en": …, "fr": …}` structs, not gettext.
4. **Registration.** Add a `resources:` entry in `pygeoapi-config.yaml` whose
   `processor.name` is the dotted class path.
5. **Docs and tests.** Add a spec in `docs/`, a row in the README table and in
   the process table of [CLAUDE.md](../CLAUDE.md#service-overview), and tests.

Backends that call slow external services cache results in a module-level
`TTLCache`. Reuse it rather than adding another cache.

## Layout

Where each piece of a process lives under `process-api/`.

```text
processes/
  wsgi.py                  gunicorn target: LocaleWSGIMiddleware(DefaultJsonFormatMiddleware(pygeoapi APP))
  response_format.py       JSON by default on process and job routes; HTML pages link them as HTML
  config.py                Every env var, as pydantic-settings classes
  <process>.py             BaseProcessor subclass: validate → resolve → backend → output
  <process>_metadata.py    PROCESS_METADATA (pygeoapi schema, {"en", "fr"} texts)
  location_utils.py        resolve_location(): farm_id | point | bbox | polygon
  backend_utils.py         LocationValidatorMixin, variable conversions
  cache_utils.py           TTLCache shared by the PAVICS/MSC/CMIP backends
  asset_url_utils.py       Public COG / preview / TileJSON hrefs (see Outputs)
  bdppad_parcels.py        ensure_bdppad_parcel(): outline → stored BDPPAD parcel,
                           for processes that send an outline outside Agri-SDSS
  vegetation_index_utils.py  Index expressions + Sentinel-2 L2A offset fix
                           (vegetation-indices and eodag-search NDVI tiles)
  jobs/                    schema (DDL), store (all job SQL), manager (pygeoapi), http (response rules)
  worker.py                process-worker entry: claim loop, one spawn child per job
  climate_backend/ weather_backend/ eo_backend/ eodag_backend/ lidar_backend/
  som_backend/
  vegetation_backend/      Planetary Computer index series for vegetation-indices
  finch_backend/           Finch WPS 1.0 client, chain and dataset registry for pavics-indicators
  hydro_backend/           Terrain hydrology (fill, MFD, slope, LS) for lidar-flowpath
config/
  pygeoapi-config.yaml     Server + process registry; ${HOST_*} filled by start.sh
  weather_datasets.yaml, climate_datasets.yaml   Dataset registries
  finch_datasets.yaml      pavics-indicators datasets (reuses the two above)
  openeo-config/           Mounted; openEO client config
scripts/start.sh           envsubst → generate OpenAPI → validate env → gunicorn
test/                      Bind-mounted at /app/process_api/test; job_api.py,
                           job_processors.py and job_store_fake.py are helpers
                           for the job tests
```
