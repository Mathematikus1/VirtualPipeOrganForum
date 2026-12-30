"""AppConfig for the media pipeline application."""
from __future__ import annotations

from django.apps import AppConfig


class MediaPipelineConfig(AppConfig):
    """Django application configuration for external media storage and transcoding."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.media_pipeline"
    verbose_name = "Media Pipeline"
