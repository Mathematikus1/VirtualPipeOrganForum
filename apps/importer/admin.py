"""Django Unfold admin registration for Personal Import Tokens and Import Batches."""
from __future__ import annotations

from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin

from apps.importer.models import ImportBatch, ImportToken


@admin.register(ImportToken)
class ImportTokenAdmin(ModelAdmin):
    list_display = (
        "name",
        "user",
        "token_prefix",
        "status_display",
        "expires_at",
        "last_used_at",
        "revoked_at",
        "created_at",
    )
    list_filter = ("revoked_at", "expires_at", "created_at")
    search_fields = ("name", "token_prefix", "user__username", "user__email")
    readonly_fields = ("id", "token_prefix", "token_hash", "last_used_at", "created_at")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)

    @admin.display(description=_("Status"))
    def status_display(self, obj: ImportToken) -> str:
        if obj.is_revoked:
            return str(_("Revoked"))
        if obj.is_expired:
            return str(_("Expired"))
        return str(_("Active"))


@admin.register(ImportBatch)
class ImportBatchAdmin(ModelAdmin):
    list_display = (
        "source",
        "user",
        "client_type",
        "items_imported",
        "items_skipped",
        "items_failed",
        "created_at",
    )
    list_filter = ("source", "client_type", "created_at")
    search_fields = ("source", "user__username", "user__email")
    readonly_fields = ("id", "created_at")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
