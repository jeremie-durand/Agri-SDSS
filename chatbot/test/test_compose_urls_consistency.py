"""Guards the internal URLs that docker-compose.yml gives chatbot-backend.

``conftest.py`` sets its own values for these variables, so the rest of the
suite never sees the compose file: a URL naming a missing service or a port the
target does not expose would only fail at runtime.

Run via ``make test-repo-consistency`` from the repo root. Inside the
chatbot-backend test image the compose file is absent, so the test skips there.
"""

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "docker-compose.yml"
ENV_TEMPLATE = REPO / ".env.example"

URL_VARIABLES: tuple[str, ...] = (
    "STAC_API_URL",
    "RASTER_API_INTERNAL_URL",
    "VECTOR_API_INTERNAL_URL",
    "VECTOR_API_URL",
    "PYGEOAPI_INTERNAL_URL",
)

_INTERPOLATION = re.compile(r"\$\{(?P<name>\w+)(?::-(?P<default>[^}]*))?\}")
_ENV_LINE = re.compile(r"^(?P<name>\w+)=(?P<value>\S*)")


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        match = _ENV_LINE.match(line)
        if match:
            values[match["name"]] = match["value"]
    return values


def _interpolate(text: str, env: dict[str, str]) -> str:
    def _resolve(match: re.Match[str]) -> str:
        value = env.get(match["name"]) or match["default"]
        assert value is not None, f"${{{match['name']}}} has no value or default"
        return value

    return _INTERPOLATION.sub(_resolve, text)


def _service_env(service: dict[str, Any]) -> dict[str, str]:
    entries = service.get("environment", [])
    return dict(entry.split("=", 1) for entry in entries if "=" in entry)


def url_errors(compose_path: Path, env_path: Path) -> list[str]:
    """Return one message per chatbot-backend URL that does not resolve."""
    env = _read_env(env_path)
    services = yaml.safe_load(compose_path.read_text())["services"]
    backend_env = _service_env(services["chatbot-backend"])
    errors: list[str] = []
    for variable in URL_VARIABLES:
        if variable not in backend_env:
            errors.append(f"{variable} is missing from chatbot-backend")
            continue
        url = urlsplit(_interpolate(backend_env[variable], env))
        if url.scheme != "http":
            errors.append(f"{variable}: scheme {url.scheme!r} is not http")
        if url.hostname not in services:
            errors.append(f"{variable}: {url.hostname!r} is not a compose service")
            continue
        exposed = {
            _interpolate(str(port), env)
            for port in services[url.hostname].get("expose", [])
        }
        if str(url.port) not in exposed:
            errors.append(
                f"{variable}: port {url.port} is not exposed by {url.hostname} "
                f"({sorted(exposed)})"
            )
    return errors


@pytest.mark.unit
def test_chatbot_backend_urls_name_exposed_service_ports() -> None:
    """Every chatbot-backend URL names a compose service and an exposed port."""
    if not COMPOSE.exists():
        pytest.skip("docker-compose.yml is not in this image")
    assert url_errors(COMPOSE, ENV_TEMPLATE) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://process-api:5001", "port 5001 is not exposed by process-api"),
        ("http://process:5000", "'process' is not a compose service"),
        ("https://process-api:5000", "scheme 'https' is not http"),
    ],
)
def test_wrong_url_is_reported(tmp_path: Path, url: str, expected: str) -> None:
    """A wrong scheme, service or port is reported for its variable."""
    compose = {
        "services": {
            "chatbot-backend": {
                "environment": [
                    "STAC_API_URL=http://stac-api:${STAC_API_PORT:-8081}",
                    "RASTER_API_INTERNAL_URL=http://stac-api:${UNSET_PORT:-8081}",
                    "VECTOR_API_INTERNAL_URL=http://stac-api:${STAC_API_PORT}",
                    "OPENAI_ORG",
                    "VECTOR_API_URL=http://stac-api:8081",
                    f"PYGEOAPI_INTERNAL_URL={url}",
                ]
            },
            "stac-api": {"expose": ["${STAC_API_PORT}"]},
            "process-api": {"expose": ["5000"]},
        }
    }
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(yaml.safe_dump(compose))
    env_path = tmp_path / ".env.example"
    env_path.write_text("STAC_API_PORT=8081   # comment\n")

    [error] = url_errors(compose_path, env_path)

    assert error.startswith("PYGEOAPI_INTERNAL_URL")
    assert expected in error


@pytest.mark.unit
def test_missing_variable_is_reported(tmp_path: Path) -> None:
    """Every missing variable is reported."""
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(
        yaml.safe_dump({"services": {"chatbot-backend": {"environment": []}}})
    )
    env_path = tmp_path / ".env.example"
    env_path.write_text("")

    errors = url_errors(compose_path, env_path)

    assert errors == [
        f"{name} is missing from chatbot-backend" for name in URL_VARIABLES
    ]
