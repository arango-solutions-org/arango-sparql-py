"""Re-export of :mod:`arango_sparql.update_detect` for the protocol routes.

The keyword scan lives outside :mod:`arango_sparql.service` so library code
(:mod:`arango_sparql.templates`) can use it without importing the service:
importing anything under ``arango_sparql.service`` runs the service package's
``__init__``, which builds the FastAPI app and calls ``load_dotenv()``.
"""

from __future__ import annotations

from ...update_detect import (
    UPDATE_KEYWORDS,
    is_sparql_update,
    strip_prologue_and_comments,
)

__all__ = [
    "UPDATE_KEYWORDS",
    "is_sparql_update",
    "strip_prologue_and_comments",
]
