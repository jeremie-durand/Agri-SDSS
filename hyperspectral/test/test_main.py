import subprocess
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg
import pytest
from hyperspectral.__main__ import EXIT_FAILURE, main
from hyperspectral.db import UnknownTableError
from sqlalchemy.exc import OperationalError

ARGS = [
    "residue",
    "--parcel-table",
    "bdppad_demo_an_2024",
    "--output-name",
    "emit_residue_2025_spring",
    "--start",
    "2025-04-01",
    "--end",
    "2025-05-31",
]


@pytest.mark.mocked
def test_options_reach_compute_residue() -> None:
    result = MagicMock(path=Path("/tmp/x.parquet"), frame=[1, 2])
    with patch("hyperspectral.__main__.compute_residue", return_value=result) as run:
        code = main(
            [*ARGS, "--months", "4,5", "--max-cloud", "20", "--inner-buffer-m", "45"]
            + ["--min-pixels", "5", "--endmembers", "4", "--max-angle", "0.25"]
        )

    request = run.call_args.args[0]
    assert code == 0
    assert request.parcel_table == "bdppad_demo_an_2024"
    assert request.output_name == "emit_residue_2025_spring"
    assert (request.start, request.end) == (date(2025, 4, 1), date(2025, 5, 31))
    assert request.months == (4, 5)
    assert request.max_cloud == 20.0
    assert request.inner_buffer_m == 45.0
    assert request.min_pixels == 5
    assert request.analysis.n_endmembers == 4
    assert request.analysis.max_angle == 0.25


@pytest.mark.mocked
def test_defaults_match_the_design() -> None:
    result = MagicMock(path=Path("/tmp/x.parquet"), frame=[])
    with patch("hyperspectral.__main__.compute_residue", return_value=result) as run:
        main(ARGS)

    request = run.call_args.args[0]
    assert request.months == (4, 5, 10, 11)
    assert (request.max_cloud, request.inner_buffer_m, request.min_pixels) == (
        30.0,
        30.0,
        3,
    )
    assert (request.analysis.n_endmembers, request.analysis.max_angle) == (6, 0.15)


@pytest.mark.mocked
def test_known_failure_exits_with_an_error_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch(
        "hyperspectral.__main__.compute_residue",
        side_effect=UnknownTableError("Parcel table public.nope does not exist"),
    ):
        code = main(ARGS)

    assert code == EXIT_FAILURE
    assert "public.nope" in caplog.text


@pytest.mark.mocked
def test_only_publish_replaces_the_table() -> None:
    result = MagicMock(path=Path("/tmp/x.parquet"), frame=[1, 2])
    with (
        patch("hyperspectral.__main__.compute_residue", return_value=result),
        patch("hyperspectral.__main__.make_engine") as make_engine,
        patch("hyperspectral.__main__.publish_residue") as publish_residue,
    ):
        without = main(ARGS)
        publish_residue.assert_not_called()
        with_publish = main([*ARGS, "--publish"])

    assert (without, with_publish) == (0, 0)
    publish_residue.assert_called_once_with(
        result.frame, "emit_residue_2025_spring", make_engine.return_value
    )
    make_engine.return_value.dispose.assert_called_once()


@pytest.mark.mocked
@pytest.mark.parametrize(
    "failure",
    [
        OperationalError("ALTER TABLE", {}, Exception("refused")),
        psycopg.OperationalError("COPY refused"),
    ],
)
def test_publication_failure_keeps_the_file_and_names_the_table(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: Exception
) -> None:
    path = tmp_path / "emit_residue_2025_spring.parquet"

    def write_file(_request: object) -> MagicMock:
        path.write_bytes(b"PAR1")
        return MagicMock(path=path, frame=[1])

    with (
        patch("hyperspectral.__main__.compute_residue", side_effect=write_file),
        patch("hyperspectral.__main__.make_engine") as make_engine,
        patch(
            "hyperspectral.__main__.publish_residue",
            side_effect=failure,
        ),
    ):
        code = main([*ARGS, "--publish"])

    assert code == EXIT_FAILURE
    assert path.exists()
    assert "public.emit_residue_2025_spring" in caplog.text
    make_engine.return_value.dispose.assert_called_once()


@pytest.mark.mocked
def test_missing_database_password_fails_only_the_publication(
    caplog: pytest.LogCaptureFixture,
) -> None:
    result = MagicMock(path=Path("/tmp/x.parquet"), frame=[1])
    with (
        patch("hyperspectral.__main__.compute_residue", return_value=result),
        patch(
            "hyperspectral.__main__.make_engine",
            side_effect=ValueError("Database password missing: POSTGRES_PASS"),
        ),
        patch("hyperspectral.__main__.publish_residue") as publish_residue,
    ):
        code = main([*ARGS, "--publish"])

    assert code == EXIT_FAILURE
    publish_residue.assert_not_called()
    assert "public.emit_residue_2025_spring" in caplog.text
    assert "POSTGRES_PASS" in caplog.text


@pytest.mark.unit
def test_bad_months_are_rejected_by_the_parser() -> None:
    with pytest.raises(SystemExit):
        main([*ARGS, "--months", "april"])


@pytest.mark.unit
def test_help_lists_the_options() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "hyperspectral", "residue", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )

    for option in (
        "--parcel-table",
        "--output-name",
        "--start",
        "--end",
        "--months",
        "--max-cloud",
        "--inner-buffer-m",
        "--min-pixels",
        "--endmembers",
        "--max-angle",
        "--publish",
    ):
        assert option in completed.stdout
