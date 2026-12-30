"""Django Unfold admin registrations for community forum models."""
from django.contrib import admin
from unfold.admin import ModelAdmin

from apps.forum.models import ForumCategory, ForumPost, ForumTopic


@admin.register(ForumCategory)
class ForumCategoryAdmin(ModelAdmin):
    list_display = (
        "position",
        "name",
        "slug",
        "is_recording_category",
        "is_sample_set_category",
        "created_at",
    )
    list_display_links = ("name",)
    list_filter = ("is_recording_category", "is_sample_set_category")
    search_fields = ("name", "slug", "description")
    prepopulated_fields = {"slug": ("name",)}
    ordering = ("position", "name")
    readonly_fields = ("id", "created_at")


@admin.register(ForumTopic)
class ForumTopicAdmin(ModelAdmin):
    list_display = (
        "title",
        "category",
        "author",
        "is_pinned",
        "is_locked",
        "post_count",
        "last_post_at",
        "deleted_at",
    )
    list_filter = ("category", "is_pinned", "is_locked", "deleted_at", "created_at")
    search_fields = ("title", "slug", "author__username")
    autocomplete_fields = ("category", "author")
    readonly_fields = ("id", "created_at")
    ordering = ("-is_pinned", "-last_post_at")


@admin.register(ForumPost)
class ForumPostAdmin(ModelAdmin):
    list_display = (
        "short_excerpt",
        "topic",
        "author",
        "depth",
        "is_pending_mod",
        "is_anonymized",
        "reaction_count",
        "created_at",
        "deleted_at",
    )
    list_filter = ("is_pending_mod", "is_anonymized", "deleted_at", "created_at")
    search_fields = ("body_markdown", "author__username", "topic__title")
    autocomplete_fields = ("topic", "author")
    readonly_fields = ("id", "created_at", "updated_at")
    ordering = ("-created_at",)

    @admin.display(description="Excerpt")
    def short_excerpt(self, obj: ForumPost) -> str:
        text = (obj.body_markdown or "").strip().replace("\n", " ")
        return (text[:75] + "…") if len(text) > 75 else text
