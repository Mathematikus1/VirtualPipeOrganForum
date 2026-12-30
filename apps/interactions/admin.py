"""Django Unfold admin registrations for interactions models."""
from django.contrib import admin
from unfold.admin import ModelAdmin

from apps.interactions.models import DirectMessage, Notification, Reaction, ReactionType


@admin.register(ReactionType)
class ReactionTypeAdmin(ModelAdmin):
    list_display = ("code", "emoji", "label", "sort_order", "is_active")
    list_editable = ("sort_order", "is_active")
    list_filter = ("is_active",)
    search_fields = ("code", "label")
    ordering = ("sort_order", "code")


@admin.register(Reaction)
class ReactionAdmin(ModelAdmin):
    list_display = ("created_at", "user", "reaction_type", "target_type", "target_id")
    list_filter = ("target_type", "reaction_type", "created_at")
    search_fields = ("user__username", "target_id")
    readonly_fields = ("id", "created_at")
    ordering = ("-created_at",)


@admin.register(DirectMessage)
class DirectMessageAdmin(ModelAdmin):
    list_display = (
        "created_at",
        "sender",
        "recipient",
        "subject",
        "is_read",
        "deleted_by_sender",
        "deleted_by_recipient",
    )
    list_filter = ("is_read", "deleted_by_sender", "deleted_by_recipient", "created_at")
    search_fields = ("sender__username", "recipient__username", "subject", "body_markdown")
    readonly_fields = ("id", "created_at")
    ordering = ("-created_at",)


@admin.register(Notification)
class NotificationAdmin(ModelAdmin):
    list_display = ("created_at", "recipient", "actor", "kind", "title", "is_read")
    list_filter = ("kind", "is_read", "created_at")
    search_fields = ("recipient__username", "actor__username", "title", "message")
    readonly_fields = ("id", "created_at")
    ordering = ("-created_at",)
