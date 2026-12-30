"""Client-side migration toolkit for Contrebombarde legacy Concert Hall -> Contrebombarde Next.

Uses only the Python 3.10+ standard library so any organist can run it without
installing third-party packages.
"""
from __future__ import annotations

__version__ = "0.1.0"

from .client import (
    AuthError,
    ImportAPIError,
    LegacySiteClient,
    MigrationError,
    MigrationState,
    NewSiteImportClient,
    OwnershipError,
)
from .parser import ContrebombardeParser, normalize_legacy_date

__all__ = [
    "__version__",
    "AuthError",
    "ContrebombardeParser",
    "ImportAPIError",
    "LegacySiteClient",
    "MigrationError",
    "MigrationState",
    "NewSiteImportClient",
    "OwnershipError",
    "normalize_legacy_date",
]
