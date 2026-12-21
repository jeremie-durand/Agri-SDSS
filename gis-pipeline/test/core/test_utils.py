"""Unit tests for core/utils.py: harmonize_name() and the report log helpers."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from gis_pipeline.core.config import Config
from gis_pipeline.core.utils import (
    add_process_to_logger,
    add_section_to_logger,
    generate_processing_report,
    harmonize_name,
)
from gis_pipeline.services.mapping import NamingPatterns

_GDF_PATTERN = NamingPatterns.PATTERN_GDF_NAME.value
_RASTER_PATTERN = NamingPatterns.PATTERN_RASTER_NAME.value
_MAX = Config.POSTGRES_MAX_NAME_LENGTH


# ------------------------------------------
# Test cases for harmonize_name() — GDF pattern
# ------------------------------------------
def test_harmonize_name_gdf_simple_name() -> None:
    """A valid lowercase name is kept as is."""
    assert harmonize_name("simple_name", _GDF_PATTERN, _MAX) == "simple_name"


def test_harmonize_name_gdf_uppercase_conversion() -> None:
    """Uppercase letters are lowercased."""
    assert harmonize_name("UPPERCASE_NAME", _GDF_PATTERN, _MAX) == "uppercase_name"


def test_harmonize_name_gdf_mixed_case_conversion() -> None:
    """Mixed case is lowercased."""
    assert harmonize_name("MixedCase_Name", _GDF_PATTERN, _MAX) == "mixedcase_name"


def test_harmonize_name_gdf_special_characters_replacement() -> None:
    """Punctuation becomes underscores, trailing ones stripped."""
    assert (
        harmonize_name("name-with.special@chars!", _GDF_PATTERN, _MAX)
        == "name_with_special_chars"
    )


def test_harmonize_name_gdf_spaces_replacement() -> None:
    """Spaces become underscores."""
    assert harmonize_name("name with spaces", _GDF_PATTERN, _MAX) == "name_with_spaces"


def test_harmonize_name_gdf_multiple_consecutive_specials() -> None:
    """A run of special characters collapses to one underscore."""
    assert (
        harmonize_name("name---with...multiple@@@specials", _GDF_PATTERN, _MAX)
        == "name_with_multiple_specials"
    )


def test_harmonize_name_gdf_leading_trailing_underscores_stripped() -> None:
    """Leading and trailing underscores are stripped."""
    assert (
        harmonize_name("___name_with_underscores___", _GDF_PATTERN, _MAX)
        == "name_with_underscores"
    )


def test_harmonize_name_gdf_numbers_preserved() -> None:
    """Digits are kept."""
    assert (
        harmonize_name("table123_with_numbers456", _GDF_PATTERN, _MAX)
        == "table123_with_numbers456"
    )


def test_harmonize_name_gdf_only_numbers() -> None:
    """A name of digits only is kept."""
    assert harmonize_name("123456", _GDF_PATTERN, _MAX) == "123456"


def test_harmonize_name_gdf_only_underscores() -> None:
    """A name of separators only becomes empty."""
    assert harmonize_name("___---...", _GDF_PATTERN, _MAX) == ""


def test_harmonize_name_gdf_empty_string_after_cleaning() -> None:
    """A name of special characters only becomes empty."""
    assert harmonize_name("!@#$%^&*()", _GDF_PATTERN, _MAX) == ""


def test_harmonize_name_gdf_whitespace_only_name_raises_error() -> None:
    """A whitespace-only name raises ValueError."""
    with pytest.raises(ValueError, match="Name must not be empty or whitespace."):
        harmonize_name("   ", _GDF_PATTERN, _MAX)


def test_harmonize_name_gdf_long_name_truncation() -> None:
    """A name over the limit is truncated and gets a hash suffix."""
    long_name = "a" * 70
    result = harmonize_name(long_name, _GDF_PATTERN, _MAX)
    assert len(result) <= _MAX
    assert result.endswith("_" + result[-6:])
    assert result.startswith("a" * (_MAX - 7))


def test_harmonize_name_gdf_long_name_with_custom_max_len() -> None:
    """A custom max_len truncates with a 6-character hash."""
    long_name = "very_long_table_name_that_exceeds_limit"
    max_len = 20
    result = harmonize_name(long_name, _GDF_PATTERN, max_len)
    assert len(result) <= max_len
    assert "_" in result
    assert len(result.split("_")[-1]) == 6


def test_harmonize_name_gdf_exactly_max_length() -> None:
    """A name exactly at max_len is kept whole."""
    max_len = 10
    exact_name = "a" * max_len
    result = harmonize_name(exact_name, _GDF_PATTERN, max_len)
    assert result == exact_name
    assert len(result) == max_len


def test_harmonize_name_gdf_one_char_over_max() -> None:
    """A name one character over max_len is shortened."""
    max_len = 10
    over_name = "a" * (max_len + 1)
    result = harmonize_name(over_name, _GDF_PATTERN, max_len)
    assert len(result) <= max_len
    assert result != over_name


def test_harmonize_name_gdf_unicode_characters() -> None:
    """A run of non-ASCII characters becomes one underscore."""
    assert (
        harmonize_name("table_with_éñ_chars", _GDF_PATTERN, _MAX)
        == "table_with___chars"
    )


def test_harmonize_name_gdf_complex_real_world_example() -> None:
    """A file-like title becomes a clean identifier."""
    assert (
        harmonize_name("My Data Table (2023) - Version 1.0.xlsx", _GDF_PATTERN, _MAX)
        == "my_data_table_2023_version_1_0_xlsx"
    )


def test_harmonize_name_gdf_sql_injection_attempt() -> None:
    """SQL punctuation is removed from the identifier."""
    assert (
        harmonize_name("table'; DROP TABLE users; --", _GDF_PATTERN, _MAX)
        == "table_drop_table_users"
    )


def test_harmonize_name_gdf_hash_consistency() -> None:
    """The same long name always gives the same result."""
    long_name = (
        "very_long_table_name_that_will_definitely_exceed_the_maximum_length_limit"
    )
    result1 = harmonize_name(long_name, _GDF_PATTERN, 20)
    result2 = harmonize_name(long_name, _GDF_PATTERN, 20)
    assert result1 == result2
    assert len(result1) == 20


def test_harmonize_name_gdf_different_long_names_different_hashes() -> None:
    """Long names sharing a prefix get different hashes."""
    result1 = harmonize_name(
        "very_long_table_name_that_will_definitely_exceed_the_maximum_length_limit_1",
        _GDF_PATTERN,
        20,
    )
    result2 = harmonize_name(
        "very_long_table_name_that_will_definitely_exceed_the_maximum_length_limit_2",
        _GDF_PATTERN,
        20,
    )
    assert result1 != result2
    assert result1[-6:] != result2[-6:]


def test_harmonize_name_gdf_preserves_valid_database_names() -> None:
    """Valid identifiers under the limit are unchanged."""
    valid_names = [
        "users",
        "user_data",
        "table_123",
        "my_table_name",
        "data2023",
        "a_very_long_but_valid_name_under_limit",
    ]
    for name in valid_names:
        if len(name) <= _MAX:
            assert harmonize_name(name, _GDF_PATTERN, _MAX) == name


@pytest.mark.parametrize(
    ("input_name", "expected"),
    [
        ("simple", "simple"),
        ("UPPER", "upper"),
        ("With Spaces", "with_spaces"),
        ("with-dashes", "with_dashes"),
        ("with.dots", "with_dots"),
        ("123numbers", "123numbers"),
        ("_underscore_", "underscore"),
        ("mix3d_Ch4rs!", "mix3d_ch4rs"),
    ],
)
def test_harmonize_name_gdf_parametrized_cases(input_name: str, expected: str) -> None:
    """Each input name gives its expected identifier."""
    assert harmonize_name(input_name, _GDF_PATTERN, _MAX) == expected


def test_harmonize_name_gdf_hash_format() -> None:
    """The hash suffix is six hexadecimal characters."""
    result = harmonize_name("a" * 100, _GDF_PATTERN, 20)
    hash_part = result.split("_")[-1]
    assert len(hash_part) == 6
    try:
        int(hash_part, 16)
        is_hex = True
    except ValueError:
        is_hex = False
    assert is_hex, f"Hash '{hash_part}' is not valid hexadecimal"


# ------------------------------------------
# Test cases for harmonize_name() — raster pattern
# ------------------------------------------


def _raster_max_len(
    filename: str, base_max: int = Config.POSTGRES_MAX_NAME_LENGTH
) -> int:
    """Return base_max minus the length of the file's lowercased suffix."""
    return base_max - len(Path(filename).suffix.lower())


def test_harmonize_name_raster_basic() -> None:
    """A valid raster stem is kept as is."""
    assert (
        harmonize_name(
            "test_raster", _RASTER_PATTERN, _raster_max_len("test_raster.tif")
        )
        == "test_raster"
    )


def test_harmonize_name_raster_with_special_characters() -> None:
    """Special characters in raster stems become underscores."""
    test_names = [
        ("raster-with-dashes.tif", "raster_with_dashes"),
        ("raster with spaces.tif", "raster_with_spaces"),
        ("raster@#$%^&*().tif", "raster"),
        ("raster(2024).tif", "raster_2024"),
        ("raster[version1].tif", "raster_version1"),
        ("raster{final}.tif", "raster_final"),
        ("_raster_.tif", "raster"),
        ("__multiple__underscores__.tif", "multiple__underscores"),
    ]
    for filename, expected in test_names:
        stem = Path(filename).stem
        result = harmonize_name(stem, _RASTER_PATTERN, _raster_max_len(filename))
        assert result == expected


def test_harmonize_name_raster_uppercase_to_lowercase() -> None:
    """Uppercase raster stems are lowercased."""
    test_cases = [
        ("RASTER.TIF", "raster"),
        ("MyRaster.TIF", "myraster"),
        ("RASTER_FILE_2024.TIF", "raster_file_2024"),
    ]
    for filename, expected in test_cases:
        stem = Path(filename).stem
        result = harmonize_name(stem, _RASTER_PATTERN, _raster_max_len(filename))
        assert result == expected


def test_harmonize_name_raster_strip_leading_trailing_underscores() -> None:
    """Leading and trailing underscores of a stem are stripped."""
    test_cases = [
        ("_raster.tif", "raster"),
        ("raster_.tif", "raster"),
        ("__raster__.tif", "raster"),
        ("___multiple___underscores___.tif", "multiple___underscores"),
    ]
    for filename, expected in test_cases:
        stem = Path(filename).stem
        result = harmonize_name(stem, _RASTER_PATTERN, _raster_max_len(filename))
        assert result == expected


def test_harmonize_name_raster_empty_string() -> None:
    """An empty raster stem raises ValueError."""
    with pytest.raises(ValueError, match="Name must not be empty or whitespace"):
        harmonize_name("", _RASTER_PATTERN, _raster_max_len(".tif"))


def test_harmonize_name_raster_whitespace_only() -> None:
    """Whitespace-only raster stems raise ValueError."""
    for whitespace_input in ["   ", "\t", "\n", "  \t\n  "]:
        with pytest.raises(ValueError, match="Name must not be empty or whitespace"):
            harmonize_name(whitespace_input, _RASTER_PATTERN, _raster_max_len(".tif"))


def test_harmonize_name_raster_max_length_truncation() -> None:
    """A raster stem over the limit is truncated with a hash."""
    max_len = 20 - len(".tif")
    long_stem = "this_is_a_very_long_raster_file_name_that_exceeds_the_limit"
    result = harmonize_name(long_stem, _RASTER_PATTERN, max_len)
    assert len(result) <= max_len
    assert "_" in result


def test_harmonize_name_raster_hash_consistency() -> None:
    """The same long raster stem always gives the same result."""
    max_len = 20 - len(".tif")
    long_stem = "extremely_long_raster_file_name_for_testing_hash_consistency"
    result1 = harmonize_name(long_stem, _RASTER_PATTERN, max_len)
    result2 = harmonize_name(long_stem, _RASTER_PATTERN, max_len)
    assert result1 == result2


def test_harmonize_name_raster_exact_max_length() -> None:
    """A raster stem exactly at max_len is kept whole."""
    max_len = 20 - len(".tif")
    exact_stem = "a" * max_len
    result = harmonize_name(exact_stem, _RASTER_PATTERN, max_len)
    assert result == exact_stem
    assert len(result) == max_len


def test_harmonize_name_raster_one_char_over_limit() -> None:
    """A raster stem one character over max_len is shortened."""
    max_len = 20 - len(".tif")
    over_limit_stem = "a" * (max_len + 1)
    result = harmonize_name(over_limit_stem, _RASTER_PATTERN, max_len)
    assert len(result) <= max_len


def test_harmonize_name_raster_numeric_names() -> None:
    """Digit-led raster stems keep their digits."""
    numeric_names = [
        ("123456.tif", "123456"),
        ("2024_01_15.tif", "2024_01_15"),
        ("001-raster-2024.tif", "001_raster_2024"),
    ]
    for filename, expected in numeric_names:
        stem = Path(filename).stem
        result = harmonize_name(stem, _RASTER_PATTERN, _raster_max_len(filename))
        assert result == expected


def test_harmonize_name_raster_unicode_characters() -> None:
    """Non-ASCII characters in raster stems are replaced."""
    unicode_names = [
        ("raster_café.tif", "raster_caf"),
        ("raster_naïve.tif", "raster_na_ve"),
        ("raster_münchen.tif", "raster_m_nchen"),
    ]
    for filename, expected in unicode_names:
        stem = Path(filename).stem
        result = harmonize_name(stem, _RASTER_PATTERN, _raster_max_len(filename))
        assert result == expected


def test_harmonize_name_raster_multiple_extensions() -> None:
    """Dots inside a raster stem become underscores."""
    multi_extension_names = [
        ("raster.backup.tif", "raster_backup"),
        ("data.2024.01.tif", "data_2024_01"),
        ("file.v1.0.final.tif", "file_v1_0_final"),
    ]
    for filename, expected in multi_extension_names:
        stem = Path(filename).stem
        result = harmonize_name(stem, _RASTER_PATTERN, _raster_max_len(filename))
        assert result == expected


@pytest.mark.unit
def test_harmonize_name_max_len_smaller_than_suffix_returns_hash_prefix() -> None:
    """A max_len below HASH_SUFFIX_LENGTH gives a hash prefix only.

    available_length is <= 0, so the result is the first max_len characters of
    the MD5 hash, with no truncated stem.
    """
    long_name = "a" * 100  # guaranteed to exceed any small max_len
    max_len = Config.HASH_HEX_LENGTH - 1  # e.g. 5 if HASH_HEX_LENGTH=6
    if max_len <= 0:
        pytest.skip("HASH_HEX_LENGTH too small for this edge case")
    result = harmonize_name(long_name, _GDF_PATTERN, max_len)
    assert len(result) <= max_len
    # Must be a hex string (only [0-9a-f] characters)
    assert all(c in "0123456789abcdef" for c in result)


@pytest.mark.unit
def test_harmonize_name_max_len_exactly_suffix_length_returns_hash_prefix() -> None:
    """max_len == HASH_SUFFIX_LENGTH means available_length == 0 → pure hash prefix."""
    long_name = "b" * 100
    max_len = Config.HASH_SUFFIX_LENGTH
    result = harmonize_name(long_name, _GDF_PATTERN, max_len)
    assert len(result) <= max_len


# ------------------------------------------
# Test cases for the logging helpers
# ------------------------------------------


@pytest.mark.unit
def test_generate_processing_report_logs_summary_header() -> None:
    """generate_processing_report must log the 'PROCESSING REPORT SUMMARY' header."""
    mock_log = MagicMock()
    generate_processing_report(
        log=mock_log,
        report_data={"vector_data": {"processed": 0, "errors": 0, "skipped": 0}},
    )

    logged_strings = [str(c.args[0]) for c in mock_log.info.call_args_list]
    assert any("PROCESSING REPORT SUMMARY" in s for s in logged_strings)


@pytest.mark.unit
def test_generate_processing_report_logs_each_data_type() -> None:
    """generate_processing_report must emit a line for every top-level key."""
    mock_log = MagicMock()
    generate_processing_report(
        log=mock_log,
        report_data={
            "vector_data": {"processed": 3, "errors": 0, "skipped": 1},
            "raster_data": {"processed": 2, "errors": 1, "skipped": 0},
        },
    )

    logged_strings = [str(c.args[0]) for c in mock_log.info.call_args_list]
    combined = " ".join(logged_strings).lower()
    assert "vector data" in combined
    assert "raster data" in combined


@pytest.mark.unit
def test_generate_processing_report_logs_stat_values() -> None:
    """generate_processing_report must log the actual counter values."""
    mock_log = MagicMock()
    generate_processing_report(
        log=mock_log,
        report_data={"vector_data": {"processed": 42, "errors": 7, "skipped": 0}},
    )

    logged_strings = [str(c.args[0]) for c in mock_log.info.call_args_list]
    combined = " ".join(logged_strings)
    assert "42" in combined
    assert "7" in combined


@pytest.mark.unit
def test_add_section_to_logger_logs_title() -> None:
    """add_section_to_logger must log the section title string."""
    mock_log = MagicMock()
    add_section_to_logger(mock_log, "My Section Title")

    logged_strings = [str(c.args[0]) for c in mock_log.info.call_args_list]
    assert any("My Section Title" in s for s in logged_strings)


@pytest.mark.unit
def test_add_process_to_logger_logs_with_prefix() -> None:
    """add_process_to_logger must log with '[PROCESS]:' prefix."""
    mock_log = MagicMock()
    add_process_to_logger(mock_log, "Running ETL")

    logged_strings = [str(c.args[0]) for c in mock_log.info.call_args_list]
    assert any("[PROCESS]:" in s and "Running ETL" in s for s in logged_strings)
