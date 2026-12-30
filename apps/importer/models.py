"""Models for Personal Import Tokens and migration batch tracking."""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class ImportToken(models.Model):
    """Short-lived, SHA-256-hashed personal token for legacy Contrebombarde migration."""

    TOKEN_PREFIX = "cbimp_"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="import_tokens",
    )
    name = models.CharField(max_length=120, default="Contrebombarde Migration")
    token_prefix = models.CharField(max_length=16)
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    expires_at = models.DateTimeField(db_index=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "revoked_at", "expires_at"]),
        ]
        verbose_name = _("Import Token")
        verbose_name_plural = _("Import Tokens")

    def __str__(self) -> str:
        return f"{self.name} ({self.token_prefix}…)"

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None and self.expires_at > timezone.now()

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    @property
    def is_expired(self) -> bool:
        return self.expires_at <= timezone.now()

    @staticmethod
    def hash_token(raw_token: str) -> str:
        """Compute the hex SHA-256 digest of a raw import token."""
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    @classmethod
    def create_token(
        cls,
        user,
        name: str = "Contrebombarde Migration",
        ttl_hours: int = 24,
    ) -> tuple[ImportToken, str]:
        """Generate a new personal import token, persist only its hash, and return (obj, raw_token)."""
        clean_name = (name or "").strip()[:120] or "Contrebombarde Migration"
        hours = max(1, min(int(ttl_hours or 24), 720))

        raw_token = f"{cls.TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        token_obj = cls.objects.create(
            user=user,
            name=clean_name,
            token_prefix=raw_token[:12],
            token_hash=cls.hash_token(raw_token),
            expires_at=timezone.now() + timedelta(hours=hours),
        )
        return token_obj, raw_token

    @classmethod
    def authenticate(cls, raw_token: str) -> ImportToken | None:
        """Validate a raw bearer token, verify account standing, update last_used_at, and return it."""
        if not raw_token or not isinstance(raw_token, str):
            return None
        candidate = raw_token.strip()
        if not candidate.startswith(cls.TOKEN_PREFIX):
            return None

        digest = cls.hash_token(candidate)
        token = cls.objects.select_related("user").filter(token_hash=digest).first()
        if token is None:
            return None

        now = timezone.now()
        if token.revoked_at is not None or token.expires_at <= now:
            return None

        user = token.user
        if (
            not user.is_active
            or getattr(user, "is_banned", False)
            or getattr(user, "deleted_at", None) is not None
        ):
            return None

        cls.objects.filter(pk=token.pk).update(last_used_at=now)
        token.last_used_at = now
        return token


class ImportBatch(models.Model):
    """Audit record summarizing a migration batch run by a browser extension, CLI, or manual job."""

    CLIENT_BROWSER_EXTENSION = "browser_extension"
    CLIENT_CLI = "cli"
    CLIENT_MANUAL = "manual"

    CLIENT_TYPE_CHOICES = [
        (CLIENT_BROWSER_EXTENSION, _("Browser Extension")),
        (CLIENT_CLI, _("CLI")),
        (CLIENT_MANUAL, _("Manual")),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="import_batches",
    )
    source = models.CharField(max_length=60, default="contrebombarde_legacy")
    client_type = models.CharField(
        max_length=30,
        default=CLIENT_BROWSER_EXTENSION,
        choices=CLIENT_TYPE_CHOICES,
    )
    items_imported = models.PositiveIntegerField(default=0)
    items_skipped = models.PositiveIntegerField(default=0)
    items_failed = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("Import Batch")
        verbose_name_plural = _("Import Batches")

    def __str__(self) -> str:
        return (
            f"{self.source} ({self.client_type}) — {self.user} "
            f"[+{self.items_imported} / ~{self.items_skipped} / !{self.items_failed}]"
        )
