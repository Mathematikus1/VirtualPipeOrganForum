"""Django application configuration for recordings."""
from __future__ import annotations

from django.apps import AppConfig


class RecordingsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.recordings"
    verbose_name = "Recordings & Concert Hall"
