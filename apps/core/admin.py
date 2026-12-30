"""Django Unfold admin registrations for core governance models."""
from django.contrib import admin
from unfold.admin import ModelAdmin

from apps.core.models import AuditLog, ConsistencyCheckRun, ModerationItem, SiteConfig


@admin.register(SiteConfig)
class SiteConfigAdmin(ModelAdmin):
    list_display = (
        "site_name",
        "maintenance_mode",
        "registration_mode",
        "captcha_backend_override",
        "max_upload_mb",
        "updated_at",
    )
    readonly_fields = ("updated_at",)
    fieldsets = (
        (
            "General & Access",
            {
                "fields": (
                    "site_name",
                    "announcement_banner",
                    "maintenance_mode",
                    "registration_mode",
                    "allow_guest_streaming",
                )
            },
        ),
        (
            "Storage & Audio Pipeline",
            {
                "fields": (
                    "max_upload_mb",
                    "default_user_quota_gb",
                    "enable_aac_fallback",
                    "opus_bitrate_kbps",
                    "aac_bitrate_kbps",
                    "archive_lossless_flac",
                    "delete_raw_after_cold_archive",
                    "soft_delete_retention_days",
                )
            },
        ),
        (
            "Trust Levels & Moderation",
            {
                "fields": (
                    "hold_tl0_uploads_for_mod",
                    "hold_tl0_posts_for_mod",
                    "tl1_min_approved_items",
                )
            },
        ),
        (
            "Layered AI Spam Filter",
            {
                "fields": (
                    "spam_ai_backend_override",
                    "spam_ai_threshold",
                    "spam_llm_custom_instructions",
                )
            },
        ),
        (
            "Anti-Bot CAPTCHA",
            {
                "fields": (
                    "captcha_backend_override",
                    "turnstile_site_key",
                    "turnstile_secret_key",
                    "updated_at",
                )
            },
        ),
    )

    def has_add_permission(self, request):
        return not SiteConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AuditLog)
class AuditLogAdmin(ModelAdmin):
    list_display = ("created_at", "action", "actor", "target_type", "target_id", "ip_address")
    list_filter = ("action", "target_type", "created_at")
    search_fields = ("action", "summary", "target_id", "actor__username")
    readonly_fields = (
        "id",
        "actor",
        "action",
        "target_type",
        "target_id",
        "summary",
        "metadata",
        "ip_address",
        "created_at",
    )
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ModerationItem)
class ModerationItemAdmin(ModelAdmin):
    list_display = (
        "created_at",
        "status",
        "reason",
        "target_type",
        "target_id",
        "reported_by",
        "resolved_by",
    )
    list_filter = ("status", "reason", "target_type", "created_at")
    search_fields = ("target_id", "details", "resolution_note")
    readonly_fields = ("id", "created_at")
    ordering = ("-created_at",)


@admin.register(ConsistencyCheckRun)
class ConsistencyCheckRunAdmin(ModelAdmin):
    list_display = (
        "created_at",
        "status",
        "trigger",
        "triggered_by",
        "repair_mode",
        "verify_checksums",
        "issues_found",
        "issues_repaired",
        "completed_at",
    )
    list_filter = ("status", "trigger", "repair_mode", "verify_checksums", "created_at")
    search_fields = ("id", "error_message", "triggered_by__username")
    readonly_fields = (
        "id",
        "status",
        "trigger",
        "triggered_by",
        "repair_mode",
        "verify_checksums",
        "issues_found",
        "issues_repaired",
        "checks_summary",
        "report_json",
        "error_message",
        "started_at",
        "completed_at",
        "created_at",
    )
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
