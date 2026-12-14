from unittest.mock import MagicMock, patch

import pytest
from hyperspectral.db import (
    UnknownTableError,
    make_engine,
    read_parcels,
    require_table,
    validate_table_name,
)
from hyperspectral.settings import DatabaseSettings


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    ["bdppad; DROP TABLE x", "Bdppad", "1table", "a" * 64, "public.bdppad", ""],
)
def test_table_name_must_be_a_plain_identifier(name: str) -> None:
    with pytest.raises(ValueError, match="Table name"):
        validate_table_name(name)


@pytest.mark.unit
def test_engine_needs_the_password_and_never_shows_it() -> None:
    with pytest.raises(ValueError, match="POSTGRES_PASS"):
        make_engine(DatabaseSettings(POSTGRES_PASS=None))

    engine = make_engine(DatabaseSettings(POSTGRES_PASS="s3cret-value"))

    assert "s3cret-value" not in repr(engine.url)
    assert engine.url.drivername == "postgresql+psycopg"


@pytest.mark.mocked
def test_unknown_table_is_named_in_the_error() -> None:
    inspector = MagicMock()
    inspector.has_table.return_value = False

    with (
        patch("hyperspectral.db.inspect", return_value=inspector),
        pytest.raises(UnknownTableError, match="public.bdppad_demo_an_2024"),
    ):
        require_table(MagicMock(), "bdppad_demo_an_2024")

    inspector.has_table.assert_called_once_with("bdppad_demo_an_2024", "public")


@pytest.mark.mocked
def test_parcels_are_read_with_result_column_names() -> None:
    inspector = MagicMock()
    inspector.has_table.return_value = True
    engine = MagicMock()

    with (
        patch("hyperspectral.db.inspect", return_value=inspector),
        patch("hyperspectral.db.gpd.read_postgis") as read_postgis,
    ):
        read_parcels(engine, "bdppad_demo_an_2025")

    query = read_postgis.call_args.args[0]
    assert "descodpr1 AS crop" in query
    assert "datetime AS crop_year" in query
    assert query.endswith("FROM public.bdppad_demo_an_2025")
    assert "ST_Transform(geometry, 4326) AS geometry" in query
    assert read_postgis.call_args.kwargs["geom_col"] == "geometry"
    assert read_postgis.call_args.kwargs["crs"] == 4326
