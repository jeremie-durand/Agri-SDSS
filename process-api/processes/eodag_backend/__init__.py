"""EODAG backend for the eodag-search OGC process."""

from .models import ALLOWED_PROVIDERS, EodagSearchInput
from .search import EodagBackend

__all__ = ["ALLOWED_PROVIDERS", "EodagBackend", "EodagSearchInput"]
