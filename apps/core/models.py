"""Core governance, configuration, moderation, audit, and rate-limit models."""
from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models


class SiteConfig(models.Model):
    """Singleton site-wide configuration (always stored at pk=1)."""

    class RegistrationMode(models.TextChoices):
        OPEN = "open", "Open registration"
        APPROVAL = "approval", "Admin approval required"
        CLOSED = "closed", "Closed"

    class CaptchaBackendOverride(models.TextChoices):
        USE_ENV = "", "Use environment default"
        ALTCHA = "altcha", "ALTCHA Proof-of-Work"
        TURNSTILE = "turnstile", "Cloudflare Turnstile"
        DISABLED = "disabled", "Disabled"

    class SpamAiBackendOverride(models.TextChoices):
        USE_ENV = "", "Use environment default"
        NONE = "none", "Heuristics only (no LLM)"
        LLAMACPP = "llamacpp", "Local llama-cpp LLM"
        ONNX = "onnx", "Local ONNX classifier"

    site_name = models.CharField(max_length=120, default="Virtual Pipe Organ")
    announcement_banner = models.TextField(blank=True, default="")
    maintenance_mode = models.BooleanField(default=False)
    registration_mode = models.CharField(
        max_length=16,
        choices=RegistrationMode.choices,
        default=RegistrationMode.OPEN,
    )

    # Storage & audio pipeline settings
    max_upload_mb = models.PositiveIntegerField(default=250)
    default_user_quota_gb = models.PositiveIntegerField(default=5)
    enable_aac_fallback = models.BooleanField(default=True)
    opus_bitrate_kbps = models.PositiveIntegerField(default=192)
    aac_bitrate_kbps = models.PositiveIntegerField(default=256)
    archive_lossless_flac = models.BooleanField(default=True)
    delete_raw_after_cold_archive = models.BooleanField(default=True)
    soft_delete_retention_days = models.PositiveIntegerField(default=14)

    # Access & trust-level moderation settings
    allow_guest_streaming = models.BooleanField(default=True)
    hold_tl0_uploads_for_mod = models.BooleanField(default=False)
    hold_tl0_posts_for_mod = models.BooleanField(default=False)
    tl1_min_approved_items = models.PositiveIntegerField(default=1)

    # Anti-bot CAPTCHA overrides
    captcha_backend_override = models.CharField(
        max_length=16,
        choices=CaptchaBackendOverride.choices,
        blank=True,
        default="",
    )
    turnstile_site_key = models.CharField(max_length=255, blank=True, default="")
    turnstile_secret_key = models.CharField(max_length=255, blank=True, default="")

    # Layered AI / heuristic spam filter settings
    spam_ai_backend_override = models.CharField(
        max_length=16,
        choices=SpamAiBackendOverride.choices,
        blank=True,
        default="",
    )
    spam_ai_threshold = models.FloatField(
        default=0.70,
        help_text="Score >= threshold (0.0-1.0) holds TL0 comments/DMs for moderator review.",
    )
    spam_llm_custom_instructions = models.TextField(
        blank=True,
        default="",
        help_text="Optional domain-specific rules appended to the local spam LLM system prompt.",
    )

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Site Configuration"
        verbose_name_plural = "Site Configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls) -> SiteConfig:
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self) -> str:
        return f"{self.site_name} Configuration"


class AuditLog(models.Model):
    """Immutable audit trail for governance, moderation, and administrative actions."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
    )
    action = models.CharField(max_length=100, db_index=True)
    target_type = models.CharField(max_length=64, blank=True, default="")
    target_id = models.CharField(max_length=128, blank=True, default="")
    summary = models.TextField()
    metadata = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["target_type", "target_id"]),
        ]

    @classmethod
    def record(
        cls,
        actor,
        action: str,
        target_type: str,
        target_id,
        summary: str,
        metadata: dict | None = None,
        request=None,
    ) -> AuditLog:
        from apps.core.antispam import get_client_ip

        resolved_actor = (
            actor if (actor is not None and getattr(actor, "is_authenticated", True)) else None
        )
        ip = get_client_ip(request) if request is not None else None
        return cls.objects.create(
            actor=resolved_actor,
            action=action,
            target_type=target_type or "",
            target_id=str(target_id) if target_id is not None else "",
            summary=summary,
            metadata=metadata if metadata is not None else {},
            ip_address=ip or None,
        )

    def __str__(self) -> str:
        return f"[{self.created_at:%Y-%m-%d %H:%M}] {self.action}: {self.summary[:60]}"


class ModerationItem(models.Model):
    """Unified moderation queue item for TL0 holds, user flags, spam, and manual review."""

    class Reason(models.TextChoices):
        TL0_HOLD = "tl0_hold", "TL0 Moderation Hold"
        USER_FLAG = "user_flag", "User Report / Flag"
        AUDIO_SPAM = "audio_spam", "Audio Spam"
        AI_SPAM = "ai_spam", "AI / Heuristic Spam Filter"
        MANUAL = "manual", "Manual Review"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    class TargetType(models.TextChoices):
        RECORDING = "recording", "Recording"
        FORUM_POST = "forum_post", "Forum Post"
        SAMPLE_SET = "sample_set", "Sample Set"
        USER = "user", "User"
        DM = "dm", "Direct Message"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reason = models.CharField(max_length=32, choices=Reason.choices, default=Reason.USER_FLAG)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    target_type = models.CharField(max_length=32, choices=TargetType.choices, db_index=True)
    target_id = models.CharField(max_length=128, db_index=True)
    reported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reports_filed",
    )
    details = models.TextField(blank=True, default="")
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="moderation_resolutions",
    )
    resolution_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"]),
            models.Index(fields=["target_type", "target_id"]),
        ]

    def __str__(self) -> str:
        return f"{self.get_status_display()} | {self.target_type}:{self.target_id} ({self.reason})"


class RateLimitEvent(models.Model):
    """Lightweight database-backed sliding-window rate-limit log."""

    key = models.CharField(max_length=255, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["key", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.key} @ {self.created_at}"


class UsedAltchaChallenge(models.Model):
    """Single-use ledger of redeemed ALTCHA challenges to prevent replay attacks."""

    challenge_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"ALTCHA {self.challenge_hash[:12]} (exp {self.expires_at:%Y-%m-%d %H:%M})"


class ConsistencyCheckRun(models.Model):
    """Persistent report of a system-wide data & media consistency verification run."""

    STATUS_QUEUED = "queued"
    STATUS_RUNNING = "running"
    STATUS_OK = "ok"
    STATUS_WARNINGS = "warnings"
    STATUS_ERRORS = "errors"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = [
        (STATUS_QUEUED, "Queued"),
        (STATUS_RUNNING, "Running"),
        (STATUS_OK, "OK"),
        (STATUS_WARNINGS, "Warnings"),
        (STATUS_ERRORS, "Errors"),
        (STATUS_FAILED, "Failed"),
    ]

    TRIGGER_WORKER = "worker"
    TRIGGER_CLI = "cli"
    TRIGGER_ADMIN = "admin"

    TRIGGER_CHOICES = [
        (TRIGGER_WORKER, "Background Worker"),
        (TRIGGER_CLI, "CLI Command"),
        (TRIGGER_ADMIN, "Admin Dashboard"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_QUEUED,
        db_index=True,
    )
    trigger = models.CharField(
        max_length=16,
        choices=TRIGGER_CHOICES,
        default=TRIGGER_CLI,
    )
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="consistency_check_runs",
    )
    repair_mode = models.BooleanField(default=False)
    verify_checksums = models.BooleanField(default=False)
    issues_found = models.PositiveIntegerField(default=0)
    issues_repaired = models.PositiveIntegerField(default=0)
    checks_summary = models.JSONField(default=dict, blank=True)
    report_json = models.JSONField(default=list, blank=True)
    error_message = models.TextField(blank=True, default="")
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Consistency Check Run"
        verbose_name_plural = "Consistency Check Runs"

    def __str__(self) -> str:
        return (
            f"ConsistencyCheckRun({self.status}, issues={self.issues_found}, "
            f"repaired={self.issues_repaired})"
        )
