"""AppConfig for the sponsorships app."""
from __future__ import annotations

from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class SponsorshipsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.sponsorships"
    verbose_name = _("Sponsorships & Supporter Tiers")
