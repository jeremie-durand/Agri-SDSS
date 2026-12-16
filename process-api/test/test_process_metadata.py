"""
Tests that apply to the PROCESS_METADATA of every process.

Markers:
  @pytest.mark.unit  — pure logic over the metadata dicts
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Iterator
from typing import Any

import processes
import pytest

METADATA_MODULES: list[str] = sorted(
    {
        name
        for _, name, _ in pkgutil.iter_modules(processes.__path__)
        if name.endswith("_metadata")
    }
)


def _strings(value: Any, path: str) -> Iterator[tuple[str, str]]:
    """Yield (path, text) for every string nested in ``value``."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _strings(item, f"{path}[{index}]")


@pytest.mark.unit
def test_every_metadata_module_is_discovered() -> None:
    assert {"lidar_flowpath_metadata", "climate_indicators_metadata"} <= set(
        METADATA_MODULES
    )


@pytest.mark.unit
@pytest.mark.parametrize("module_name", METADATA_MODULES)
def test_metadata_text_has_no_angle_brackets(module_name: str) -> None:
    """pygeoapi serves < and > as &lt and &gt without a semicolon."""
    metadata = importlib.import_module(f"processes.{module_name}").PROCESS_METADATA

    offending = [
        path
        for path, text in _strings(metadata, module_name)
        if {"<", ">"} & set(text)
    ]

    assert offending == []
