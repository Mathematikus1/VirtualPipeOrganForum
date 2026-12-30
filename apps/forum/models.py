"""Models for the Virtual Pipe Organ community forum with nested reply trees."""
from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify


class ForumCategory(models.Model):
    """Top-level forum board/category."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=130, unique=True)
    description = models.TextField(blank=True)
    position = models.PositiveSmallIntegerField(default=0)
    is_recording_category = models.BooleanField(
        default=False,
        help_text="Holds auto-created Concert Hall recording discussion threads.",
    )
    is_sample_set_category = models.BooleanField(
        default=False,
        help_text="Holds organ sample set discussion threads.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "name"]
        verbose_name = "Forum Category"
        verbose_name_plural = "Forum Categories"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)[:125] or str(self.id)[:8]
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        return reverse("forum:category_detail", kwargs={"slug": self.slug})

    def __str__(self) -> str:
        return self.name


class ForumTopic(models.Model):
    """A forum discussion thread, optionally linked 1-to-1 with a Recording or SampleSet."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    category = models.ForeignKey(
        ForumCategory,
        on_delete=models.CASCADE,
        related_name="topics",
    )
    title = models.CharField(max_length=240)
    slug = models.SlugField(max_length=260, blank=True, db_index=True)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="forum_topics",
    )
    recording = models.OneToOneField(
        "recordings.Recording",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="forum_topic",
    )
    sample_set = models.OneToOneField(
        "catalog.SampleSet",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="forum_topic",
    )
    is_pinned = models.BooleanField(default=False, db_index=True)
    is_locked = models.BooleanField(default=False)
    post_count = models.PositiveIntegerField(default=0)
    last_post_at = models.DateTimeField(default=timezone.now, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-is_pinned", "-last_post_at"]
        indexes = [
            models.Index(fields=["category", "deleted_at", "-is_pinned", "-last_post_at"]),
            models.Index(fields=["deleted_at", "-last_post_at"]),
        ]

    def save(self, *args, **kwargs):
        if not self.slug and self.title:
            self.slug = slugify(self.title)[:250]
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        return reverse("forum:topic_detail", kwargs={"pk": self.pk})

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    @property
    def display_author(self) -> str:
        if getattr(self.author, "deleted_at", None):
            return "[deleted]"
        return self.author.username

    @property
    def is_author_linked(self) -> bool:
        return not bool(getattr(self.author, "deleted_at", None))

    def __str__(self) -> str:
        return self.title


class ForumPost(models.Model):
    """A post or nested reply within a ForumTopic."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    topic = models.ForeignKey(
        ForumTopic,
        on_delete=models.CASCADE,
        related_name="posts",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replies",
    )
    depth = models.PositiveSmallIntegerField(default=0)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="forum_posts",
    )
    body_markdown = models.TextField()
    is_anonymized = models.BooleanField(
        default=False,
        help_text="GDPR account deletion preserves thread structure under [deleted].",
    )
    is_pending_mod = models.BooleanField(default=False, db_index=True)
    reaction_count = models.PositiveIntegerField(default=0)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["topic", "created_at"]),
            models.Index(fields=["topic", "deleted_at", "is_pending_mod"]),
        ]

    @property
    def visual_depth(self) -> int:
        """Cap visual indentation at 5 levels so nested replies remain readable on mobile."""
        return min(self.depth, 5)

    @property
    def display_author(self) -> str:
        if self.is_anonymized or getattr(self.author, "deleted_at", None):
            return "[deleted]"
        return self.author.username

    @property
    def is_author_linked(self) -> bool:
        return not (self.is_anonymized or getattr(self.author, "deleted_at", None))

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    def get_absolute_url(self) -> str:
        return f"{reverse('forum:topic_detail', kwargs={'pk': self.topic_id})}#post-{self.pk}"

    def __str__(self) -> str:
        return f"Post by {self.display_author} in {self.topic.title[:48]}"
