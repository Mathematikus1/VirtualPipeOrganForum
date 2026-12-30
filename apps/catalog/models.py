"""Catalog models: composers, musical taxonomies, VPO software, sample sets, and photos."""
from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.urls import reverse
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _


def _generate_unique_slug(
    instance: models.Model,
    base_text: str,
    *,
    secondary_text: str = "",
    max_length: int = 220,
) -> str:
    """Build a unique slug for ``instance`` against all rows (including soft-deleted ones)."""
    model_cls = instance.__class__
    manager = getattr(model_cls, "_base_manager", model_cls._default_manager)

    def _clean(text: str) -> str:
        cleaned = slugify(text or "")
        return cleaned[:max_length].rstrip("-")

    primary = _clean(base_text) or "item"
    candidates = [primary]
    if secondary_text:
        combined = _clean(f"{base_text} {secondary_text}")
        if combined and combined != primary:
            candidates.append(combined)

    for candidate in candidates:
        if not manager.filter(slug=candidate).exclude(pk=instance.pk).exists():
            return candidate

    root = candidates[-1]
    counter = 2
    while True:
        suffix = f"-{counter}"
        slug = f"{root[: max_length - len(suffix)].rstrip('-')}{suffix}"
        if not manager.filter(slug=slug).exclude(pk=instance.pk).exists():
            return slug
        counter += 1


def _derive_sort_name(full_name: str) -> str:
    """Derive a default 'Last, First' sort key from a composer's display name."""
    cleaned = " ".join((full_name or "").strip().split())
    if not cleaned:
        return ""
    if "," in cleaned:
        return cleaned
    parts = cleaned.split(" ")
    if len(parts) == 1:
        return cleaned
    return f"{parts[-1]}, {' '.join(parts[:-1])}"


class Composer(models.Model):
    """Organ and classical repertoire composer."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200, unique=True)
    sort_name = models.CharField(
        max_length=200,
        blank=True,
        db_index=True,
        help_text='Alphabetical sort key, e.g. "Bach, Johann Sebastian".',
    )
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    birth_year = models.IntegerField(null=True, blank=True)
    death_year = models.IntegerField(null=True, blank=True)
    nationality = models.CharField(max_length=100, blank=True)
    bio = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_composers",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_name", "name"]
        indexes = [
            models.Index(fields=["sort_name"]),
            models.Index(fields=["name"]),
        ]

    def save(self, *args, **kwargs) -> None:
        if not self.sort_name:
            self.sort_name = _derive_sort_name(self.name)
        if not self.slug:
            self.slug = _generate_unique_slug(self, self.name, max_length=220)
        super().save(*args, **kwargs)

    @property
    def lifespan_display(self) -> str:
        if self.birth_year and self.death_year:
            return f"{self.birth_year}–{self.death_year}"
        if self.birth_year:
            return f"b. {self.birth_year}"
        if self.death_year:
            return f"d. {self.death_year}"
        return ""

    def __str__(self) -> str:
        return self.name


class PeriodGenre(models.Model):
    """Musical era or repertoire genre (e.g., Baroque, Romantic, Improvisation)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=140, unique=True, blank=True)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Period / Genre"
        verbose_name_plural = "Periods & Genres"

    def save(self, *args, **kwargs) -> None:
        if not self.slug:
            self.slug = _generate_unique_slug(self, self.name, max_length=140)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class LiturgicalSeason(models.Model):
    """Liturgical season tag for sacred organ repertoire."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=140, unique=True, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Liturgical Season"
        verbose_name_plural = "Liturgical Seasons"

    def save(self, *args, **kwargs) -> None:
        if not self.slug:
            self.slug = _generate_unique_slug(self, self.name, max_length=140)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class VPOSoftware(models.Model):
    """Virtual Pipe Organ platform or real pipe organ indicator."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=140, unique=True, blank=True)
    website_url = models.URLField(blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "VPO Software"
        verbose_name_plural = "VPO Software"

    def save(self, *args, **kwargs) -> None:
        if not self.slug:
            self.slug = _generate_unique_slug(self, self.name, max_length=140)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class SampleSetQuerySet(models.QuerySet):
    """Custom queryset helpers for active and moderation-visible sample sets."""

    def active(self) -> SampleSetQuerySet:
        return self.filter(deleted_at__isnull=True)

    def published(self) -> SampleSetQuerySet:
        return self.filter(deleted_at__isnull=True, is_pending_mod=False)

    def visible_to(self, user) -> SampleSetQuerySet:
        qs = self.filter(deleted_at__isnull=True)
        if user is not None and getattr(user, "is_authenticated", False):
            if (
                getattr(user, "is_superuser", False)
                or getattr(user, "is_staff", False)
                or getattr(user, "is_moderator", False)
                or getattr(user, "is_curator", False)
            ):
                return qs
            return qs.filter(Q(is_pending_mod=False) | Q(created_by=user))
        return qs.filter(is_pending_mod=False)


class SampleSet(models.Model):
    """Virtual Pipe Organ sample set or pipe organ instrument directory entry."""

    class Acoustics(models.TextChoices):
        DRY = "dry", _("Dry")
        SEMI_DRY = "semi_dry", _("Semi-Dry")
        WET = "wet", _("Wet")
        SURROUND = "surround", _("Surround")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    producer = models.CharField(max_length=160, db_index=True)
    organ_builder = models.CharField(max_length=160, blank=True, db_index=True)
    location = models.CharField(max_length=200, blank=True)
    country = models.CharField(max_length=100, blank=True, db_index=True)
    year_built = models.PositiveIntegerField(null=True, blank=True)
    manuals = models.PositiveSmallIntegerField(null=True, blank=True)
    pedal_keys = models.PositiveSmallIntegerField(null=True, blank=True)
    stops = models.PositiveIntegerField(null=True, blank=True)
    ranks = models.PositiveIntegerField(null=True, blank=True)
    acoustics = models.CharField(
        max_length=16,
        choices=Acoustics.choices,
        default=Acoustics.WET,
        db_index=True,
    )
    compatible_software = models.ManyToManyField(
        VPOSoftware,
        blank=True,
        related_name="sample_sets",
    )
    is_free = models.BooleanField(default=False, db_index=True)
    official_url = models.URLField(blank=True)
    description = models.TextField(blank=True, help_text="Supports Markdown formatting.")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_sample_sets",
    )
    owners = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="owned_sample_sets",
    )
    maintainers = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="maintained_sample_sets",
        help_text="Sample set owners/producers authorized to view usage statistics for this instrument.",
    )
    reaction_count = models.PositiveIntegerField(default=0)
    is_pending_mod = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SampleSetQuerySet.as_manager()

    class Meta:
        ordering = ["name", "producer"]
        indexes = [
            models.Index(fields=["producer", "acoustics"]),
            models.Index(fields=["deleted_at", "is_pending_mod"]),
            models.Index(fields=["-reaction_count", "name"]),
        ]

    def save(self, *args, **kwargs) -> None:
        if not self.slug:
            self.slug = _generate_unique_slug(
                self,
                self.name,
                secondary_text=self.producer,
                max_length=220,
            )
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        return reverse("catalog:sample_set_detail", kwargs={"slug": self.slug})

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    @property
    def primary_photo(self) -> SampleSetPhoto | None:
        prefetched = getattr(self, "_prefetched_objects_cache", {}).get("photos")
        if prefetched is not None:
            for photo in prefetched:
                if photo and bool(photo.image):
                    return photo
            return None
        return self.photos.exclude(Q(image="") | Q(image__isnull=True)).first()

    @property
    def location_display(self) -> str:
        parts = [p for p in (self.location, self.country) if p]
        return ", ".join(parts)

    def __str__(self) -> str:
        if self.producer:
            return f"{self.name} ({self.producer})"
        return self.name


class SampleSetPhoto(models.Model):
    """Photo gallery image for a SampleSet (console, facade, pipes, church interior)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sample_set = models.ForeignKey(
        SampleSet,
        on_delete=models.CASCADE,
        related_name="photos",
    )
    image = models.ImageField(upload_to="sample_sets/")
    caption = models.CharField(max_length=200, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="uploaded_sample_set_photos",
    )
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "created_at"]

    def __str__(self) -> str:
        if self.caption:
            return f"{self.sample_set.name} — {self.caption}"
        return f"Photo for {self.sample_set.name}"
