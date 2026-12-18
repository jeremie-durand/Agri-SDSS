"""Unit tests of bbox_for_region."""

import pytest
from tools.quebec_zones import bbox_for_region


@pytest.mark.unit
class TestBboxForRegion:
    """bbox_for_region maps a region name to its bounding box."""

    def test_returns_bbox_string_for_known_region(self) -> None:
        """A known region gives its bbox string."""
        result = bbox_for_region("estrie")
        assert result == "-72.5,45.0,-71.0,45.8"

    def test_case_insensitive(self) -> None:
        """The lookup ignores case."""
        assert bbox_for_region("Estrie") == bbox_for_region("estrie")
        assert bbox_for_region("ESTRIE") == bbox_for_region("estrie")

    def test_strips_whitespace(self) -> None:
        """The lookup ignores surrounding whitespace."""
        assert bbox_for_region("  estrie  ") == bbox_for_region("estrie")

    def test_raises_for_unknown_region(self) -> None:
        """An unknown region raises ValueError naming it."""
        with pytest.raises(ValueError, match="Unknown region 'atlantis'"):
            bbox_for_region("atlantis")

    def test_error_message_lists_known_regions(self) -> None:
        """The error message lists the known regions."""
        with pytest.raises(ValueError, match="estrie"):
            bbox_for_region("unknown")

    @pytest.mark.parametrize(
        "region", ["estrie", "montérégie", "chaudière-appalaches", "bas-saint-laurent"]
    )
    def test_all_defined_regions_resolve(self, region: str) -> None:
        """Every defined region gives a four-value bbox."""
        result = bbox_for_region(region)
        assert isinstance(result, str)
        assert result.count(",") == 3
