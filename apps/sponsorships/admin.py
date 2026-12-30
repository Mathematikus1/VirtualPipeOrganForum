"""Django Unfold admin registrations for supporter tiers, providers, sponsorships, and webhooks."""
from __future__ import annotations

from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin

from apps.sponsorships.models import (
    SponsorshipProviderConfig,
    SponsorshipWebhookEvent,
    SupporterTier,
    UserSponsorship,
)
from apps.sponsorships.services import sync_user_supporter_benefits


@admin.register(SupporterTier)
class SupporterTierAdmin(ModelAdmin):
    list_display = (
        "name",
        "slug",
        "monthly_display",
        "bonus_storage_gb",
        "badge_label",
        "badge_color",
        "sort_order",
        "is_active",
    )
    list_filter = ("is_active", "badge_color", "currency")
    search_fields = ("name", "slug", "badge_label", "description")
    prepopulated_fields = {"slug": ("name",)}
    ordering = ("sort_order", "min_monthly_cents", "name")
    readonly_fields = ("id", "created_at", "updated_at")
    fieldsets = (
        (
            _("Tier Identity & Badge"),
            {
                "fields": (
                    "id",
                    "name",
                    "slug",
                    "badge_label",
                    "badge_icon",
                    "badge_color",
                    "sort_order",
                    "is_active",
                )
            },
        ),
        (
            _("Contribution & Storage Perks"),
            {
                "fields": (
                    "min_monthly_cents",
                    "currency",
                    "bonus_storage_gb",
                )
            },
        ),
        (
            _("Descriptions"),
            {
                "fields": (
                    "description",
                    "perks_markdown",
                    "created_at",
                    "updated_at",
                )
            },
        ),
    )


@admin.register(SponsorshipProviderConfig)
class SponsorshipProviderConfigAdmin(ModelAdmin):
    list_display = (
        "display_name",
        "provider_code",
        "is_enabled",
        "donate_url",
        "webhook_secret_env_var",
        "sort_order",
        "updated_at",
    )
    list_filter = ("is_enabled",)
    search_fields = ("display_name", "provider_code", "webhook_secret_env_var")
    ordering = ("sort_order", "display_name")
    readonly_fields = ("id", "updated_at")


@admin.register(UserSponsorship)
class UserSponsorshipAdmin(ModelAdmin):
    list_display = (
        "user",
        "tier",
        "provider",
        "status",
        "amount_cents",
        "currency",
        "started_at",
        "current_period_end",
    )
    list_filter = ("status", "provider", "tier")
    search_fields = ("user__username", "user__email", "external_id", "notes")
    autocomplete_fields = ("user",)
    readonly_fields = ("id", "created_at", "updated_at")
    ordering = ("-started_at", "-created_at")
    fieldsets = (
        (
            _("Supporter & Tier"),
            {
                "fields": (
                    "id",
                    "user",
                    "tier",
                    "status",
                )
            },
        ),
        (
            _("Provider & Billing"),
            {
                "fields": (
                    "provider",
                    "external_id",
                    "amount_cents",
                    "currency",
                    "started_at",
                    "current_period_end",
                    "cancelled_at",
                )
            },
        ),
        (
            _("Notes & Metadata"),
            {
                "fields": (
                    "notes",
                    "metadata",
                    "created_at",
                    "updated_at",
                )
            },
        ),
    )

    def save_model(self, request, obj, form, change):
        previous_user = None
        if change and obj.pk:
            existing = (
                UserSponsorship.objects.select_related("user")
                .filter(pk=obj.pk)
                .first()
            )
            if existing is not None and existing.user_id != obj.user_id:
                previous_user = existing.user

        super().save_model(request, obj, form, change)
        sync_user_supporter_benefits(obj.user, actor=request.user, request=request)
        if previous_user is not None:
            sync_user_supporter_benefits(previous_user, actor=request.user, request=request)

    def delete_model(self, request, obj):
        affected_user = obj.user
        super().delete_model(request, obj)
        sync_user_supporter_benefits(affected_user, actor=request.user, request=request)

    def delete_queryset(self, request, queryset):
        affected_users = list({sp.user for sp in queryset.select_related("user")})
        super().delete_queryset(request, queryset)
        for affected_user in affected_users:
            sync_user_supporter_benefits(affected_user, actor=request.user, request=request)


@admin.register(SponsorshipWebhookEvent)
class SponsorshipWebhookEventAdmin(ModelAdmin):
    list_display = (
        "received_at",
        "provider",
        "event_type",
        "external_event_id",
        "processed_ok",
    )
    list_filter = ("provider", "processed_ok", "received_at")
    search_fields = ("external_event_id", "event_type", "error_message")
    readonly_fields = (
        "id",
        "provider",
        "external_event_id",
        "event_type",
        "payload",
        "processed_ok",
        "error_message",
        "received_at",
    )
    ordering = ("-received_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
