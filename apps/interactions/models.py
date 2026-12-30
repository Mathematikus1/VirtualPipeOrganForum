"""Models for curated reactions, direct messages, and user notifications."""
from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models


class ReactionType(models.Model):
    """Admin-configurable fixed curated reaction set."""

    code = models.SlugField(max_length=40, unique=True)
    label = models.CharField(max_length=60)
    emoji = models.CharField(max_length=16, default="👍")
    sort_order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "code"]
        verbose_name = "Reaction Type"
        verbose_name_plural = "Reaction Types"

    def __str__(self) -> str:
        return f"{self.emoji} {self.label} ({self.code})"


class Reaction(models.Model):
    """A user's curated reaction to a recording, sample set, or forum post."""

    TARGET_RECORDING = "recording"
    TARGET_SAMPLE_SET = "sample_set"
    TARGET_FORUM_POST = "forum_post"

    TARGET_CHOICES = [
        (TARGET_RECORDING, "Recording"),
        (TARGET_SAMPLE_SET, "Sample Set"),
        (TARGET_FORUM_POST, "Forum Post"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="reactions",
    )
    reaction_type = models.ForeignKey(
        ReactionType,
        on_delete=models.CASCADE,
        related_name="reactions",
    )
    target_type = models.CharField(
        max_length=30,
        choices=TARGET_CHOICES,
        db_index=True,
    )
    target_id = models.CharField(max_length=64, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("user", "reaction_type", "target_type", "target_id")]
        indexes = [
            models.Index(fields=["target_type", "target_id"]),
            models.Index(fields=["target_type", "target_id", "created_at"]),
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.user} -> {self.reaction_type.code} on {self.target_type}:{self.target_id}"


class DirectMessage(models.Model):
    """Private Markdown direct message between two musicians."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sent_messages",
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="received_messages",
    )
    subject = models.CharField(max_length=200, blank=True)
    body_markdown = models.TextField()
    is_read = models.BooleanField(default=False, db_index=True)
    is_pending_mod = models.BooleanField(default=False, db_index=True)
    spam_score = models.FloatField(null=True, blank=True)
    spam_reason = models.CharField(max_length=255, blank=True, default="")
    deleted_by_sender = models.BooleanField(default=False)
    deleted_by_recipient = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["recipient", "is_read", "deleted_by_recipient"]),
            models.Index(fields=["sender", "recipient", "created_at"]),
        ]

    def __str__(self) -> str:
        subj = f" — {self.subject}" if self.subject else ""
        return f"DM {self.sender} -> {self.recipient}{subj}"


class Notification(models.Model):
    """In-app notification for replies, comments, reactions, DMs, moderation, and system events."""

    KIND_REPLY = "reply"
    KIND_RECORDING_COMMENT = "recording_comment"
    KIND_REACTION = "reaction"
    KIND_DM = "dm"
    KIND_MODERATION = "moderation"
    KIND_SYSTEM = "system"

    KIND_CHOICES = [
        (KIND_REPLY, "Forum Reply"),
        (KIND_RECORDING_COMMENT, "Recording Comment"),
        (KIND_REACTION, "Reaction"),
        (KIND_DM, "Direct Message"),
        (KIND_MODERATION, "Moderation"),
        (KIND_SYSTEM, "System"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_notifications",
    )
    kind = models.CharField(max_length=30, choices=KIND_CHOICES, default=KIND_SYSTEM)
    title = models.CharField(max_length=220)
    message = models.TextField(blank=True)
    link_url = models.CharField(max_length=300, blank=True)
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["recipient", "is_read", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"[{self.kind}] {self.recipient}: {self.title}"
