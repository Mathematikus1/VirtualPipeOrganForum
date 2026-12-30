"""Django Unfold admin registration for recordings, recitals, playlists, and play events."""
from __future__ import annotations

from django.contrib import admin
from unfold.admin import ModelAdmin, TabularInline

from apps.recordings.models import (
    PlayEvent,
    Playlist,
    PlaylistItem,
    Recital,
    RecitalItem,
    Recording,
)


class RecitalItemInline(TabularInline):
    model = RecitalItem
    extra = 0
    autocomplete_fields = ("recording",)


class PlaylistItemInline(TabularInline):
    model = PlaylistItem
    extra = 0
    autocomplete_fields = ("recording",)


@admin.register(Recording)
class RecordingAdmin(ModelAdmin):
    list_display = (
        "title",
        "uploader",
        "composer_display",
        "status",
        "duration_sec",
        "play_count",
        "reaction_count",
        "comment_count",
        "published_at",
        "created_at",
    )
    list_filter = (
        "status",
        "acoustics",
        "is_live_performance",
        "allow_download",
        "license",
        "created_at",
    )
    search_fields = (
        "title",
        "catalogue_number",
        "composer_freetext",
        "tags",
        "uploader__username",
        "description",
    )
    readonly_fields = (
        "id",
        "duration_sec",
        "integrated_lufs",
        "true_peak_db",
        "audio_codec_info",
        "play_count",
        "reaction_count",
        "comment_count",
        "created_at",
    )
    filter_horizontal = ("sample_sets",)
    date_hierarchy = "created_at"
    ordering = ("-created_at",)


@admin.register(Recital)
class RecitalAdmin(ModelAdmin):
    list_display = ("title", "curator", "is_public", "created_at", "deleted_at")
    list_filter = ("is_public", "created_at")
    search_fields = ("title", "description", "curator__username")
    readonly_fields = ("id", "created_at")
    inlines = (RecitalItemInline,)


@admin.register(Playlist)
class PlaylistAdmin(ModelAdmin):
    list_display = ("title", "owner", "is_public", "created_at", "deleted_at")
    list_filter = ("is_public", "created_at")
    search_fields = ("title", "description", "owner__username")
    readonly_fields = ("id", "created_at")
    inlines = (PlaylistItemInline,)


@admin.register(PlayEvent)
class PlayEventAdmin(ModelAdmin):
    list_display = ("recording", "user", "ip_hash_short", "created_at")
    list_filter = ("created_at",)
    search_fields = ("recording__title", "user__username", "ip_hash")
    readonly_fields = ("id", "recording", "user", "ip_hash", "session_key", "created_at")
    date_hierarchy = "created_at"

    @admin.display(description="IP Hash")
    def ip_hash_short(self, obj: PlayEvent) -> str:
        return obj.ip_hash[:12] + "…" if obj.ip_hash else ""
