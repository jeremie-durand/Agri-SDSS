"""Finch WPS 1.0 client: async POST XML Execute, status polling, CSV download.

Only this module knows the WPS protocol. It submits one step at a time with
``storeExecuteResponse`` and ``status`` set, polls the ``statusLocation`` until
the step ends, and maps every remote failure onto a translated
``ProcessorExecuteError``.
"""

from __future__ import annotations

import io
import json
import logging
import os
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from pygeoapi.process.base import ProcessorExecuteError

from agri_i18n import _

from ..config import FinchConfig

logger = logging.getLogger(__name__)

WPS_NS: str = "http://www.opengis.net/wps/1.0.0"
OWS_NS: str = "http://www.opengis.net/ows/1.1"
XLINK_NS: str = "http://www.w3.org/1999/xlink"
MAX_XML_BYTES: int = 1024 * 1024
MAX_ZIP_BYTES: int = 20 * 1024 * 1024
BUSY_TEXT: str = "maximum number of parallel running processes"

ET.register_namespace("wps", WPS_NS)
ET.register_namespace("ows", OWS_NS)
ET.register_namespace("xlink", XLINK_NS)


@dataclass(frozen=True)
class FinchReference:
    """An input passed to Finch by URL (OPeNDAP dataset or a previous output)."""

    href: str


@dataclass(frozen=True)
class FinchGeoJSON:
    """An inline GeoJSON input (``average_polygon`` ``shape``)."""

    data: Mapping[str, Any]


FinchValue = str | FinchReference | FinchGeoJSON
FinchInputs = Mapping[str, FinchValue | Sequence[FinchValue]]


@dataclass(frozen=True)
class FinchStepResult:
    """A finished Finch step: its process id, status document and outputs."""

    process: str
    status_url: str
    outputs: dict[str, str]


class _RemoteFailure(Exception):
    """Finch or its response failed; the message is the English cause for the log."""


class _DeadlinePassed(Exception):
    """The chain deadline passed before Finch answered."""


class _ServiceBusy(Exception):
    """Finch refused the step because its slots are full."""


class _ServiceNotStarting(Exception):
    """Finch kept the step queued (``ProcessAccepted``) past the accept limit."""


def _failure_error() -> ProcessorExecuteError:
    return ProcessorExecuteError(
        _(
            "The PAVICS remote computation service (Finch) failed. "
            "Please try again later."
        )
    )


def _timeout_error() -> ProcessorExecuteError:
    return ProcessorExecuteError(
        _(
            "The PAVICS remote computation service (Finch) did not finish in "
            "time. Please try again later."
        )
    )


def _busy_error() -> ProcessorExecuteError:
    return ProcessorExecuteError(
        _(
            "The PAVICS remote computation service (Finch) is busy. "
            "Please try again later."
        )
    )


def _not_starting_error() -> ProcessorExecuteError:
    return ProcessorExecuteError(
        _(
            "The PAVICS remote computation service (Finch), run by Ouranos, is "
            "not starting computations at the moment. The problem is on the "
            "Ouranos side, not in Agri-SDSS. Please try again later."
        )
    )


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _q(namespace: str, name: str) -> str:
    return f"{{{namespace}}}{name}"


def build_execute_xml(process: str, inputs: FinchInputs) -> bytes:
    """Return the WPS 1.0 ``Execute`` body asking for an async, stored response."""
    root = ET.Element(_q(WPS_NS, "Execute"), {"service": "WPS", "version": "1.0.0"})
    ET.SubElement(root, _q(OWS_NS, "Identifier")).text = process
    data_inputs = ET.SubElement(root, _q(WPS_NS, "DataInputs"))
    for name, value in inputs.items():
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            node = ET.SubElement(data_inputs, _q(WPS_NS, "Input"))
            ET.SubElement(node, _q(OWS_NS, "Identifier")).text = name
            if isinstance(item, FinchReference):
                ET.SubElement(
                    node, _q(WPS_NS, "Reference"), {_q(XLINK_NS, "href"): item.href}
                )
                continue
            data = ET.SubElement(node, _q(WPS_NS, "Data"))
            if isinstance(item, FinchGeoJSON):
                complex_data = ET.SubElement(
                    data,
                    _q(WPS_NS, "ComplexData"),
                    {"mimeType": "application/geo+json"},
                )
                complex_data.text = json.dumps(item.data)
            else:
                ET.SubElement(data, _q(WPS_NS, "LiteralData")).text = str(item)
    form = ET.SubElement(root, _q(WPS_NS, "ResponseForm"))
    document = ET.SubElement(
        form,
        _q(WPS_NS, "ResponseDocument"),
        {"storeExecuteResponse": "true", "status": "true"},
    )
    output = ET.SubElement(document, _q(WPS_NS, "Output"), {"asReference": "true"})
    ET.SubElement(output, _q(OWS_NS, "Identifier")).text = "output"
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _exception_texts(root: ET.Element) -> list[str]:
    texts: list[str] = []
    for element in root.iter():
        if _local(element.tag) != "Exception":
            continue
        code = element.get("exceptionCode", "")
        text = " ".join(
            (child.text or "").strip()
            for child in element
            if _local(child.tag) == "ExceptionText"
        )
        texts.append(f"{code}: {text}".strip(": "))
    return texts


def _is_busy(texts: list[str]) -> bool:
    return any(
        text.startswith("ServerBusy") or BUSY_TEXT in text.lower() for text in texts
    )


@dataclass(frozen=True)
class _Status:
    state: str
    status_url: str
    outputs: dict[str, str]
    errors: list[str]


def _parse_status(root: ET.Element) -> _Status:
    if _local(root.tag) == "ExceptionReport":
        return _Status("ExceptionReport", "", {}, _exception_texts(root))
    if root.tag != _q(WPS_NS, "ExecuteResponse"):
        raise _RemoteFailure(f"unexpected WPS document root {root.tag}")
    status = root.find(_q(WPS_NS, "Status"))
    if status is None or not len(status):
        raise _RemoteFailure("WPS ExecuteResponse without a Status")
    state_element = status[0]
    outputs: dict[str, str] = {}
    for output in root.iterfind(
        f"{_q(WPS_NS, 'ProcessOutputs')}/{_q(WPS_NS, 'Output')}"
    ):
        identifier = output.findtext(_q(OWS_NS, "Identifier"), default="").strip()
        reference = output.find(_q(WPS_NS, "Reference"))
        if reference is None:
            continue
        href = reference.get("href") or reference.get(_q(XLINK_NS, "href"))
        if identifier and href:
            outputs[identifier] = href
    return _Status(
        _local(state_element.tag),
        root.get("statusLocation", ""),
        outputs,
        _exception_texts(state_element),
    )


class FinchClient:
    """Run single Finch processes over WPS 1.0 and fetch their CSV results."""

    def __init__(
        self,
        config: FinchConfig | None = None,
        session: requests.Session | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config or FinchConfig()
        self.session = session or requests.Session()
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._outage_marker = Path(self.config.FINCH_OUTAGE_MARKER)
        self._origin = self._url_origin(self.config.FINCH_URL)

    @property
    def url(self) -> str:
        """The Finch WPS endpoint every request goes to."""
        return self.config.FINCH_URL

    def new_deadline(self) -> float:
        """Return the clock value at which a chain started now must end."""
        return self._clock() + self.config.FINCH_TIMEOUT_SECONDS

    def run_step(
        self, process: str, inputs: FinchInputs, deadline: float
    ) -> FinchStepResult:
        """Submit one Finch process and poll it until it ends or ``deadline``.

        Raises:
            ProcessorExecuteError: translated failure, busy, not-starting or
                timeout message.
        """
        if self._outage_recorded():
            logger.warning(
                "Finch step %s not sent: outage recorded in %s less than %s s ago",
                process,
                self._outage_marker,
                self.config.FINCH_OUTAGE_COOLDOWN_SECONDS,
            )
            raise _not_starting_error()
        status_url = ""
        left_queue = False
        try:
            submitted = self._clock()
            status = self._fetch_status(
                "POST",
                self.url,
                deadline,
                data=build_execute_xml(process, inputs),
                headers={"Content-Type": "text/xml"},
            )
            status_url = status.status_url
            while True:
                if not left_queue and status.state in (
                    "ProcessStarted",
                    "ProcessPaused",
                    "ProcessSucceeded",
                ):
                    left_queue = True
                    self._clear_outage()
                if status.state not in (
                    "ProcessAccepted",
                    "ProcessStarted",
                    "ProcessPaused",
                ):
                    break
                if not status_url:
                    raise _RemoteFailure("running step without a statusLocation")
                now = self._clock()
                if now >= deadline:
                    raise _DeadlinePassed(f"still {status.state}")
                if (
                    status.state == "ProcessAccepted"
                    and now - submitted >= self.config.FINCH_ACCEPT_TIMEOUT_SECONDS
                ):
                    raise _ServiceNotStarting(f"still ProcessAccepted: {status_url}")
                self._sleep(min(self.config.FINCH_POLL_SECONDS, deadline - now))
                status = self._fetch_status("GET", status_url, deadline)
            if status.state == "ProcessSucceeded":
                if "output" not in status.outputs:
                    raise _RemoteFailure("succeeded without an 'output' reference")
                for href in status.outputs.values():
                    self._check_origin(href)
                return FinchStepResult(process, status_url, status.outputs)
            if status.state == "ExceptionReport" and _is_busy(status.errors):
                raise _ServiceBusy("; ".join(status.errors))
            raise _RemoteFailure(f"{status.state}: {'; '.join(status.errors)}")
        except _DeadlinePassed as exc:
            logger.warning(
                "Finch step %s past the chain deadline (%s): %s",
                process,
                status_url or self.url,
                exc,
            )
            raise _timeout_error() from exc
        except _ServiceBusy as exc:
            logger.warning("Finch busy on step %s: %s", process, exc)
            raise _busy_error() from exc
        except _ServiceNotStarting as exc:
            logger.warning("Finch not starting step %s: %s", process, exc)
            self._record_outage()
            raise _not_starting_error() from exc
        except _RemoteFailure as exc:
            logger.warning(
                "Finch step %s failed (%s): %s", process, status_url or self.url, exc
            )
            raise _failure_error() from exc
        except requests.RequestException as exc:
            if self._clock() >= deadline:
                logger.warning(
                    "Finch step %s cut off by the chain deadline (%s): %s",
                    process,
                    status_url or self.url,
                    exc,
                )
                raise _timeout_error() from exc
            logger.warning(
                "Finch unreachable on step %s (%s): %s",
                process,
                status_url or self.url,
                exc,
            )
            raise _failure_error() from exc

    def download_csv(self, url: str, deadline: float) -> str:
        """Download a Finch ``output_format=csv`` zip and return its CSV text.

        Raises:
            ProcessorExecuteError: translated failure or timeout message.
        """
        try:
            self._check_origin(url)
            with self._request("GET", url, deadline) as response:
                if not response.ok:
                    raise _RemoteFailure(f"HTTP {response.status_code}")
                content = self._read_capped(response, MAX_ZIP_BYTES, deadline)
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                names = [n for n in archive.namelist() if n.endswith(".csv")]
                if not names:
                    raise _RemoteFailure("no CSV file in the Finch zip")
                if archive.getinfo(names[0]).file_size > MAX_ZIP_BYTES:
                    raise _RemoteFailure("CSV in the Finch zip is too large")
                return archive.read(names[0]).decode("utf-8")
        except _DeadlinePassed as exc:
            logger.warning("Finch CSV download past the chain deadline (%s)", url)
            raise _timeout_error() from exc
        except (_RemoteFailure, zipfile.BadZipFile, UnicodeDecodeError) as exc:
            logger.warning("Finch CSV unreadable (%s): %s", url, exc)
            raise _failure_error() from exc
        except requests.RequestException as exc:
            if self._clock() >= deadline:
                logger.warning("Finch CSV download cut off by the deadline (%s)", url)
                raise _timeout_error() from exc
            logger.warning("Finch CSV download failed (%s): %s", url, exc)
            raise _failure_error() from exc

    def _request(
        self, method: str, url: str, deadline: float, **kwargs: Any
    ) -> requests.Response:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise _DeadlinePassed(f"before {method} {url}")
        response = self.session.request(
            method,
            url,
            timeout=min(self.config.FINCH_REQUEST_TIMEOUT_SECONDS, remaining),
            stream=True,
            allow_redirects=False,
            **kwargs,
        )
        if 300 <= response.status_code < 400:
            response.close()
            raise _RemoteFailure(f"HTTP {response.status_code} redirect from {url}")
        return response

    def _fetch_status(
        self, method: str, url: str, deadline: float, **kwargs: Any
    ) -> _Status:
        with self._request(method, url, deadline, **kwargs) as response:
            content = self._read_capped(response, MAX_XML_BYTES, deadline)
        try:
            root = ET.fromstring(content)
        except ET.ParseError as exc:
            raise _RemoteFailure(
                f"HTTP {response.status_code}, unparsable WPS response: {exc}"
            ) from exc
        status = _parse_status(root)
        if status.status_url:
            self._check_origin(status.status_url)
        if status.state != "ExceptionReport" and not response.ok:
            raise _RemoteFailure(f"HTTP {response.status_code} with a {status.state}")
        return status

    def _read_capped(
        self, response: requests.Response, limit: int, deadline: float
    ) -> bytes:
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_content(chunk_size=65536):
            size += len(chunk)
            if size > limit:
                raise _RemoteFailure(f"Finch response larger than {limit} bytes")
            if self._clock() >= deadline:
                raise _DeadlinePassed("while reading a Finch response")
            chunks.append(chunk)
        return b"".join(chunks)

    def _outage_recorded(self) -> bool:
        try:
            recorded_at = os.stat(self._outage_marker).st_mtime
        except FileNotFoundError:
            return False
        except OSError as exc:
            logger.warning(
                "Cannot read the Finch outage marker %s: %s", self._outage_marker, exc
            )
            return False
        age = self._wall_clock() - recorded_at
        return age < self.config.FINCH_OUTAGE_COOLDOWN_SECONDS

    def _record_outage(self) -> None:
        now = self._wall_clock()
        try:
            self._outage_marker.touch()
            os.utime(self._outage_marker, (now, now))
        except OSError as exc:
            logger.warning(
                "Cannot write the Finch outage marker %s: %s", self._outage_marker, exc
            )

    def _clear_outage(self) -> None:
        try:
            self._outage_marker.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "Cannot remove the Finch outage marker %s: %s",
                self._outage_marker,
                exc,
            )

    @staticmethod
    def _url_origin(url: str) -> tuple[str, str]:
        parts = urlsplit(url)
        return parts.scheme.lower(), parts.netloc.lower()

    def _check_origin(self, url: str) -> None:
        if self._url_origin(url) != self._origin:
            raise _RemoteFailure(f"URL outside the Finch origin: {url}")
