"""Quebec SDSS (Spatial Decision Support System) tools.

Plain async functions following the upstream FunctionTool pattern, called by
the /sdss/query agent loop in sdss_api.py.
"""

import asyncio
import logging
import os
import time
from contextvars import ContextVar
from typing import Any

import httpx

from agri_i18n import _, get_locale

logger = logging.getLogger(__name__)

PYGEOAPI_URL = os.environ.get("PYGEOAPI_INTERNAL_URL", "http://process-api:5000")
PROCESS_WAIT_SECONDS: float = float(
    os.environ.get("CHATBOT_PROCESS_WAIT_SECONDS", "480")
)
PROCESS_POLL_SECONDS: float = 3.0
# Tool results go to the external LLM, so only processes that return public
# data are listed: som-predict-soil and som-field-match return private fields.
CHATBOT_PROCESSES: frozenset[str] = frozenset(
    {
        "climate-indicators",
        "climate-timeseries",
        "eodag-search",
        "lidar-fetch",
        "lidar-flowpath",
        "msc-observations",
        "pedo-coverage",
        "sentinel-fetch",
        "vegetation-indices",
        "water-distance",
        "weather-timeseries",
    }
)
STILL_RUNNING_MESSAGE: str = (
    "The job is still running on the server and will finish on its own. "
    "Tell the user it was started and give them the job_url, where they can "
    "follow it and read its results. Do not run the process again."
)

_wait_deadline: ContextVar[float | None] = ContextVar(
    "process_wait_deadline", default=None
)


class ProcessJobFailedError(RuntimeError):
    """An async process job ended ``failed``; the message is the job's."""


def start_process_wait_budget() -> None:
    """Start the process wait budget of the current request.

    Every process tool call of the request shares one ``PROCESS_WAIT_SECONDS``
    budget, so their waits together stay below the request's timeout.
    """
    _wait_deadline.set(time.monotonic() + PROCESS_WAIT_SECONDS)


def _locale_headers() -> dict[str, str]:
    """Forward the request's language to process-api.

    These are server-side calls, so no browser header reaches them. Without
    this the process catalog and error messages fed to the LLM would always
    be the platform default, whatever language the user is chatting in.
    """
    return {"Accept-Language": get_locale()}


async def predict_soil_organic_matter(
    lat: float, lon: float, land_use: str
) -> dict[str, Any]:
    """Predicts soil organic matter potential for a Quebec agricultural location."""
    raise NotImplementedError


async def query_agricultural_parcels(region: str) -> dict[str, Any]:
    """Returns agricultural parcel boundaries and attributes for a Quebec region."""
    raise NotImplementedError


async def search_soil_datasets(keywords: str) -> dict[str, Any]:
    """Searches available STAC datasets related to soil organic matter in Quebec."""
    raise NotImplementedError


async def run_som_process(parcel_id: str, year: int) -> dict[str, Any]:
    """Runs an OGC process to compute soil organic matter potential for a parcel."""
    raise NotImplementedError


def _refusal(process_id: str) -> dict[str, str]:
    """Return the translated error for a process outside ``CHATBOT_PROCESSES``."""
    return {
        "error": _(
            "The process {process_id} is not available in the assistant."
        ).format(process_id=process_id)
    }


async def list_pygeoapi_processes() -> list[dict[str, Any]]:
    """List the OGC processes available to the assistant.

    Call this first to discover what spatial analyses are possible.
    Returns a list of objects with id, title, and description.
    """
    async with httpx.AsyncClient(timeout=10, headers=_locale_headers()) as client:
        resp = await client.get(f"{PYGEOAPI_URL}/processes?f=json")
        resp.raise_for_status()
        data = resp.json()
        return [
            {
                "id": p["id"],
                "title": p.get("title", ""),
                "description": p.get("description", ""),
            }
            for p in data.get("processes", [])
            if p.get("id") in CHATBOT_PROCESSES
        ]


async def get_process_schema(process_id: str) -> dict[str, Any]:
    """Get the full input/output schema for a specific OGC process.

    Call this before executing a process to understand required inputs.
    Returns the process metadata including inputs and outputs schemas.
    """
    if process_id not in CHATBOT_PROCESSES:
        return _refusal(process_id)
    async with httpx.AsyncClient(timeout=10, headers=_locale_headers()) as client:
        resp = await client.get(f"{PYGEOAPI_URL}/processes/{process_id}?f=json")
        resp.raise_for_status()
        return resp.json()


async def execute_pygeoapi_process(
    process_id: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """Execute an OGC API process on the Process API server.

    Use list_pygeoapi_processes to discover available processes and
    get_process_schema to know what inputs each one requires.
    Returns the process outputs as a dict. Long processes (Sentinel, LiDAR)
    run as server jobs and may take several minutes; if one
    is still running when the wait ends, the result is
    {"job_id", "job_url", "status", "message"} instead of the outputs.
    """
    if process_id not in CHATBOT_PROCESSES:
        return _refusal(process_id)
    async with httpx.AsyncClient(timeout=30, headers=_locale_headers()) as client:
        resp = await client.post(
            f"{PYGEOAPI_URL}/processes/{process_id}/execution",
            json={"inputs": inputs},
            headers={"Prefer": "respond-async"},
        )
        resp.raise_for_status()
        if resp.status_code != 201:
            return resp.json()
        return await _wait_for_job(client, resp.headers["Location"])


async def _wait_for_job(client: httpx.AsyncClient, location: str) -> dict[str, Any]:
    """Poll a job on the internal URL until it finishes or the wait ends."""
    job_id = location.rstrip("/").rsplit("/", 1)[-1]
    job_url = f"{PYGEOAPI_URL}/jobs/{job_id}"
    deadline = _wait_deadline.get()
    if deadline is None:
        deadline = time.monotonic() + PROCESS_WAIT_SECONDS
    while True:
        await asyncio.sleep(PROCESS_POLL_SECONDS)
        resp = await client.get(f"{job_url}?f=json")
        resp.raise_for_status()
        job = resp.json()
        status = job.get("status")
        if status == "successful":
            results = await client.get(f"{job_url}/results?f=json")
            results.raise_for_status()
            return results.json()
        if status == "failed":
            raise ProcessJobFailedError(job.get("message") or f"Job {job_id} failed")
        if time.monotonic() + PROCESS_POLL_SECONDS >= deadline:
            logger.info("Stopped waiting for job %s (%s)", job_id, status)
            return {
                "job_id": job_id,
                "job_url": location,
                "status": status,
                "message": STILL_RUNNING_MESSAGE,
            }
