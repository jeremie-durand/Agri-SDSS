"""EODAG backend for the eodag-search OGC process and its raw product search."""

from .models import ALLOWED_PROVIDERS, EodagSearchInput
from .search import EodagBackend

__all__ = ["ALLOWED_PROVIDERS", "EodagBackend", "EodagSearchInput"]
