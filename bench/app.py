"""The application as the concurrency run serves it: ``specivo.main:app`` with the bench's fixed query vector."""

from __future__ import annotations

from bench.patches import patch_query_vector
from specivo.main import app

patch_query_vector()

__all__ = ["app"]
