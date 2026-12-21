"""Unit tests for services/mapping.py enums and helpers."""

import re

import pytest

from gis_pipeline.services.mapping import (
    AttributeNullValues,
    ColumnMappings,
    ColumnName,
    DefaultMetadata,
    NamingPatterns,
    SupportedRasterFormats,
    SupportedVectorFormats,
)

# ---------------------------------------------------------------------------
# TestColumnName
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestColumnName:
    """ColumnName normalises its canonical name and aliases."""

    def test_canonical_lowercased(self) -> None:
        """The canonical name is lowercased."""
        assert ColumnName("GID").canonical == "gid"

    def test_single_string_alias_becomes_list(self) -> None:
        """A single string alias is wrapped in a list."""
        col = ColumnName("geometry", alias="geom")
        assert col.alias == ["geom"]

    def test_none_alias_becomes_empty_list(self) -> None:
        """No alias gives an empty list."""
        col = ColumnName("bbox")
        assert col.alias == []

    def test_aliases_lowercased(self) -> None:
        """Aliases are lowercased."""
        col = ColumnName("x", alias=["LAT", "Y"])
        assert col.alias == ["lat", "y"]

    def test_iterable_aliases_preserved(self) -> None:
        """Every alias of an iterable is kept."""
        col = ColumnName("gid", alias=["id", "station_id", "no"])
        assert "id" in col.alias
        assert "station_id" in col.alias
        assert len(col.alias) == 3


# ---------------------------------------------------------------------------
# TestColumnMappingsFind
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestColumnMappingsFind:
    """ColumnMappings.find() resolves a column name or alias."""

    def test_find_by_canonical(self) -> None:
        """find() matches a canonical name."""
        assert ColumnMappings.find("gid") == ColumnMappings.GID

    def test_find_by_alias_id(self) -> None:
        """find() matches the id alias of GID."""
        assert ColumnMappings.find("id") == ColumnMappings.GID

    def test_find_by_alias_lat(self) -> None:
        """find() matches the lat alias of LATITUDE."""
        assert ColumnMappings.find("lat") == ColumnMappings.LATITUDE

    def test_find_case_insensitive(self) -> None:
        """find() ignores case."""
        assert ColumnMappings.find("GID") == ColumnMappings.GID
        assert ColumnMappings.find("DATETIME") == ColumnMappings.DATETIME

    def test_find_strips_whitespace(self) -> None:
        """find() strips surrounding whitespace."""
        assert ColumnMappings.find("  gid  ") == ColumnMappings.GID

    def test_find_unknown_returns_none(self) -> None:
        """find() returns None for an unknown column."""
        assert ColumnMappings.find("unknown_col") is None

    def test_find_empty_string_returns_none(self) -> None:
        """find() returns None for an empty name."""
        assert ColumnMappings.find("") is None

    @pytest.mark.parametrize(
        ("alias", "expected"),
        [
            ("station_id", ColumnMappings.GID),
            ("geom", ColumnMappings.GEOMETRY),
            ("date", ColumnMappings.DATETIME),
            ("lon", ColumnMappings.LONGITUDE),
            ("properties", ColumnMappings.METADATA),
            ("y", ColumnMappings.LATITUDE),
            ("x", ColumnMappings.LONGITUDE),
        ],
    )
    def test_find_known_aliases(self, alias: str, expected: ColumnMappings) -> None:
        """Each known alias maps to its column."""
        assert ColumnMappings.find(alias) == expected


# ---------------------------------------------------------------------------
# TestAttributeNullValues
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAttributeNullValues:
    """AttributeNullValues lists the tokens read as null."""

    def test_contains_empty_string(self) -> None:
        """The empty string is a null value."""
        values = {m.value for m in AttributeNullValues}
        assert "" in values

    def test_contains_none(self) -> None:
        """None is a null value."""
        values = {m.value for m in AttributeNullValues}
        assert None in values

    def test_full_set_of_values(self) -> None:
        """The null values are exactly the listed tokens."""
        values = {m.value for m in AttributeNullValues}
        assert values == {"", "na", "Na", "NA", "n/a", "N/A", None}


# ---------------------------------------------------------------------------
# TestDefaultMetadata
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestDefaultMetadata:
    """DefaultMetadata gives the fallback metadata fields."""

    def test_get_defaults_returns_dict(self) -> None:
        """get_defaults() returns a dict."""
        result = DefaultMetadata.get_defaults()
        assert isinstance(result, dict)

    def test_get_defaults_has_source_key(self) -> None:
        """The defaults set source to unknown."""
        result = DefaultMetadata.get_defaults()
        assert "source" in result
        assert result["source"] == "unknown"

    def test_get_defaults_has_description_key(self) -> None:
        """The defaults include a description."""
        result = DefaultMetadata.get_defaults()
        assert "description" in result

    def test_datetime_is_epoch(self) -> None:
        """The fallback datetime is the Unix epoch."""
        assert DefaultMetadata.DATETIME.value == "1970-01-01T00:00:00Z"

    def test_get_defaults_does_not_include_datetime(self) -> None:
        """The defaults leave out the fallback datetime."""
        # datetime is a fallback constant, not a default metadata field
        result = DefaultMetadata.get_defaults()
        assert "datetime" not in result


# ---------------------------------------------------------------------------
# TestNamingPatterns
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestNamingPatterns:
    """NamingPatterns regexes for identifiers."""

    def test_gdf_pattern_replaces_special_chars(self) -> None:
        """The GDF pattern matches spaces and dashes."""
        result = re.sub(NamingPatterns.PATTERN_GDF_NAME.value, "_", "foo bar-baz")
        assert result == "foo_bar_baz"

    def test_gdf_pattern_keeps_valid_chars(self) -> None:
        """The GDF pattern leaves letters, digits and underscores."""
        result = re.sub(NamingPatterns.PATTERN_GDF_NAME.value, "_", "valid_name_123")
        assert result == "valid_name_123"

    def test_valid_pg_identifier_rejects_digit_start(self) -> None:
        """A PostgreSQL identifier cannot start with a digit."""
        assert re.match(NamingPatterns.VALID_PG_IDENTIFIER.value, "123abc") is None

    def test_valid_pg_identifier_accepts_underscore_start(self) -> None:
        """A PostgreSQL identifier may start with an underscore."""
        assert re.match(NamingPatterns.VALID_PG_IDENTIFIER.value, "_valid") is not None


# ---------------------------------------------------------------------------
# TestSupportedFormats
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestSupportedFormats:
    """The supported vector and raster file extensions."""

    def test_vector_formats_include_csv(self) -> None:
        """CSV is a supported vector format."""
        values = {f.value for f in SupportedVectorFormats}
        assert ".csv" in values

    def test_vector_formats_include_shp(self) -> None:
        """Shapefile is a supported vector format."""
        values = {f.value for f in SupportedVectorFormats}
        assert ".shp" in values

    def test_raster_formats_complete(self) -> None:
        """The raster formats are exactly .tif and .tiff."""
        values = {f.value for f in SupportedRasterFormats}
        assert values == {".tif", ".tiff"}

    def test_raster_and_vector_formats_are_disjoint(self) -> None:
        """No extension is both a raster and a vector format."""
        vector = {f.value for f in SupportedVectorFormats}
        raster = {f.value for f in SupportedRasterFormats}
        assert vector.isdisjoint(raster)
