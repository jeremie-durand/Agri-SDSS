from unittest.mock import MagicMock, patch

import geopandas as gpd
import pytest
from hyperspectral.db import (
    UnknownTableError,
    make_engine,
    publish_residue,
    read_parcels,
    require_table,
    validate_residue_table_name,
    validate_table_name,
)
from hyperspectral.settings import DatabaseSettings
from shapely.geometry import box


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


@pytest.mark.unit
@pytest.mark.parametrize(
    "name",
    ["bdppad_residue", "som_field_boundaries", "emit_residue_", "emit_x"],
)
def test_residue_table_name_needs_the_emit_residue_prefix(name: str) -> None:
    with pytest.raises(ValueError, match="emit_residue_"):
        validate_residue_table_name(name)


@pytest.fixture
def results() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {"idanpar": [7, 9], "cai_mean": [0.4, 0.8]},
        geometry=[box(0, 0, 1, 1), box(1, 0, 2, 1)],
        crs=4326,
        index=[5, 6],
    )


@pytest.mark.mocked
def test_publication_replaces_the_table_and_keys_it_by_gid(
    results: gpd.GeoDataFrame,
) -> None:
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value

    with patch.object(gpd.GeoDataFrame, "to_postgis", autospec=True) as to_postgis:
        publish_residue(results, "emit_residue_2025_spring", engine)

    written, name, target = to_postgis.call_args.args
    assert (name, target) == ("emit_residue_2025_spring", connection)
    assert to_postgis.call_args.kwargs == {
        "schema": "public",
        "if_exists": "replace",
        "index": False,
    }
    assert list(written.columns) == ["gid", "idanpar", "cai_mean", "geometry"]
    assert written["gid"].tolist() == [1, 2]
    assert written["idanpar"].tolist() == [7, 9]
    statement = str(connection.execute.call_args.args[0])
    assert statement == (
        "ALTER TABLE public.emit_residue_2025_spring ADD PRIMARY KEY (gid)"
    )
    assert "gid" not in results.columns


@pytest.mark.mocked
@pytest.mark.parametrize("name", ["bdppad_demo_an_2024", "emit_residue_x; DROP"])
def test_publication_refuses_a_name_outside_the_prefix(
    results: gpd.GeoDataFrame, name: str
) -> None:
    engine = MagicMock()

    with pytest.raises(ValueError):
        publish_residue(results, name, engine)

    engine.begin.assert_not_called()
