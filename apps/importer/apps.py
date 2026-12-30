"""AppConfig for the legacy Contrebombarde importer."""
from __future__ import annotations

from django.apps import AppConfig


class ImporterConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.importer"
    verbose_name = "Contrebombarde Importer"
