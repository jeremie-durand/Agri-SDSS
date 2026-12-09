"""The OpenAPI document stac-api builds matches the committed plan."""

import difflib
from pathlib import Path

import pytest
from stac_api.test import openapi_plan

MAX_DIFF_LINES = 80


def plan_mismatch(rendered: str, plan_path: Path) -> str | None:
    """Failure message when the plan is missing or differs, else None."""
    regenerate = f"Regenerate it and review the diff: {openapi_plan.REGENERATE_COMMAND}"
    if not plan_path.is_file():
        return f"OpenAPI plan {plan_path.name} is missing. {regenerate}"
    committed = plan_path.read_text(encoding="utf-8")
    if committed == rendered:
        return None
    diff: list[str] = list(
        difflib.unified_diff(
            committed.splitlines(),
            rendered.splitlines(),
            fromfile=f"committed {plan_path.name}",
            tofile="create_app().openapi()",
            lineterm="",
        )
    )
    shown: list[str] = diff[:MAX_DIFF_LINES]
    if len(diff) > MAX_DIFF_LINES:
        shown.append(f"... {len(diff) - MAX_DIFF_LINES} more diff lines")
    return "\n".join(
        [f"stac-api OpenAPI differs from {plan_path.name}.", *shown, regenerate]
    )


@pytest.mark.unit
def test_openapi_matches_committed_plan() -> None:
    message = plan_mismatch(openapi_plan.render(), openapi_plan.PLAN_PATH)
    assert message is None, message


@pytest.mark.unit
def test_mismatch_message_shows_diff_and_command(tmp_path: Path) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text('{\n  "a": 1\n}\n', encoding="utf-8")

    message = plan_mismatch('{\n  "a": 2\n}\n', plan)

    assert message is not None
    assert '-  "a": 1' in message
    assert '+  "a": 2' in message
    assert openapi_plan.REGENERATE_COMMAND in message


@pytest.mark.unit
def test_mismatch_message_caps_the_diff(tmp_path: Path) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text("".join(f"old {n}\n" for n in range(200)), encoding="utf-8")

    message = plan_mismatch("".join(f"new {n}\n" for n in range(200)), plan)

    assert message is not None
    lines = message.splitlines()
    marker = next(i for i, line in enumerate(lines) if "more diff lines" in line)
    assert len(lines[1:marker]) == MAX_DIFF_LINES
    assert openapi_plan.REGENERATE_COMMAND in message


@pytest.mark.unit
def test_missing_plan_names_the_command(tmp_path: Path) -> None:
    message = plan_mismatch("{}\n", tmp_path / "absent.json")

    assert message is not None
    assert "missing" in message
    assert openapi_plan.REGENERATE_COMMAND in message


@pytest.mark.unit
def test_matching_plan_passes(tmp_path: Path) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text("{}\n", encoding="utf-8")

    assert plan_mismatch("{}\n", plan) is None
