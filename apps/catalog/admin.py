"""Django Unfold admin registrations for catalog models."""
from django.contrib import admin
from unfold.admin import ModelAdmin, TabularInline

from apps.catalog.models import (
    Composer,
    LiturgicalSeason,
    PeriodGenre,
    SampleSet,
    SampleSetPhoto,
    VPOSoftware,
)


class SampleSetPhotoInline(TabularInline):
    model = SampleSetPhoto
    extra = 1
    fields = ("image", "caption", "sort_order", "uploaded_by")
    readonly_fields = ("created_at",)


@admin.register(SampleSet)
class SampleSetAdmin(ModelAdmin):
    list_display = (
        "name",
        "producer",
        "organ_builder",
        "country",
        "acoustics",
        "stops",
        "is_free",
        "reaction_count",
        "is_pending_mod",
        "deleted_at",
    )
    list_filter = (
        "acoustics",
        "is_free",
        "is_pending_mod",
        "compatible_software",
        "country",
        "deleted_at",
    )
    search_fields = ("name", "slug", "producer", "organ_builder", "location", "country", "description")
    prepopulated_fields = {"slug": ("name",)}
    filter_horizontal = ("compatible_software", "owners", "maintainers")
    readonly_fields = ("id", "reaction_count", "created_at", "updated_at")
    inlines = [SampleSetPhotoInline]
    fieldsets = (
        (
            "Identity",
            {
                "fields": (
                    "id",
                    "name",
                    "slug",
                    "producer",
                    "organ_builder",
                    "location",
                    "country",
                    "year_built",
                )
            },
        ),
        (
            "Technical Specifications",
            {
                "fields": (
                    "manuals",
                    "pedal_keys",
                    "stops",
                    "ranks",
                    "acoustics",
                    "compatible_software",
                    "is_free",
                    "official_url",
                )
            },
        ),
        (
            "Description & Ownership",
            {
                "fields": (
                    "description",
                    "created_by",
                    "maintainers",
                    "owners",
                )
            },
        ),
        (
            "Moderation & Metadata",
            {
                "fields": (
                    "reaction_count",
                    "is_pending_mod",
                    "deleted_at",
                    "created_at",
                    "updated_at",
                )
            },
        ),
    )


@admin.register(SampleSetPhoto)
class SampleSetPhotoAdmin(ModelAdmin):
    list_display = ("sample_set", "caption", "sort_order", "uploaded_by", "created_at")
    list_filter = ("created_at",)
    search_fields = ("sample_set__name", "caption", "uploaded_by__username")
    readonly_fields = ("id", "created_at")
    ordering = ("sample_set", "sort_order", "created_at")


@admin.register(Composer)
class ComposerAdmin(ModelAdmin):
    list_display = ("name", "sort_name", "birth_year", "death_year", "nationality", "created_at")
    list_filter = ("nationality",)
    search_fields = ("name", "sort_name", "slug", "nationality", "bio")
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = ("id", "created_at")
    ordering = ("sort_name", "name")


@admin.register(PeriodGenre)
class PeriodGenreAdmin(ModelAdmin):
    list_display = ("name", "slug")
    search_fields = ("name", "slug", "description")
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = ("id",)


@admin.register(LiturgicalSeason)
class LiturgicalSeasonAdmin(ModelAdmin):
    list_display = ("name", "slug")
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = ("id",)


@admin.register(VPOSoftware)
class VPOSoftwareAdmin(ModelAdmin):
    list_display = ("name", "slug", "website_url")
    search_fields = ("name", "slug", "website_url")
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = ("id",)
