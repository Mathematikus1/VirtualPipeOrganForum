"""Models for non-profit supporter tiers, provider configs, user sponsorships, and webhook events."""
from __future__ import annotations

import re
import uuid
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

GIB = 1024 * 1024 * 1024

CURRENCY_SYMBOLS: dict[str, str] = {
    "EUR": "€",
    "USD": "$",
    "GBP": "£",
    "CHF": "CHF ",
}

WEBHOOK_SECRET_ENV_VAR_RE = re.compile(r"^SPONSORSHIP_WEBHOOK_SECRET_[A-Z0-9_]+$")
ENV_VAR_NAME_RE = WEBHOOK_SECRET_ENV_VAR_RE


class SupporterTier(models.Model):
    """Configurable non-profit supporter tier granting a badge and bonus storage quota."""

    BADGE_GOLD = "gold"
    BADGE_BURGUNDY = "burgundy"
    BADGE_EMERALD = "emerald"
    BADGE_SAPPHIRE = "sapphire"

    BADGE_COLOR_CHOICES = [
        (BADGE_GOLD, _("Gold")),
        (BADGE_BURGUNDY, _("Burgundy")),
        (BADGE_EMERALD, _("Emerald")),
        (BADGE_SAPPHIRE, _("Sapphire")),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(
        max_length=80,
        unique=True,
        help_text=_("Display name of the supporter tier (e.g. Principal 8')."),
    )
    slug = models.SlugField(max_length=90, unique=True)
    badge_label = models.CharField(
        max_length=40,
        help_text=_("Short label shown inside the supporter badge (e.g. Principal 8' Supporter)."),
    )
    badge_icon = models.CharField(max_length=16, default="★")
    badge_color = models.CharField(
        max_length=24,
        choices=BADGE_COLOR_CHOICES,
        default=BADGE_GOLD,
    )
    min_monthly_cents = models.PositiveIntegerField(
        default=500,
        help_text=_("Minimum monthly contribution in minor currency units (e.g. 500 = 5.00 EUR)."),
    )
    currency = models.CharField(max_length=8, default="EUR")
    bonus_storage_gb = models.PositiveIntegerField(
        default=10,
        help_text=_("Extra storage quota in GiB granted while this tier is active."),
    )
    sort_order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    description = models.TextField(blank=True)
    perks_markdown = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "min_monthly_cents", "name"]
        verbose_name = _("Supporter Tier")
        verbose_name_plural = _("Supporter Tiers")

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)[:90] or str(self.id)[:12]
        self.currency = ((self.currency or "EUR").strip().upper()[:8]) or "EUR"
        super().save(*args, **kwargs)

    @property
    def bonus_storage_bytes(self) -> int:
        return max(0, int(self.bonus_storage_gb or 0)) * GIB

    @property
    def monthly_display(self) -> str:
        curr = (self.currency or "EUR").strip().upper()
        cents = int(self.min_monthly_cents or 0)
        symbol = CURRENCY_SYMBOLS.get(curr)
        if symbol is not None:
            if cents % 100 == 0:
                amount = f"{cents // 100}"
            else:
                amount = f"{cents / 100:.2f}"
            return f"{symbol}{amount} / mo"
        return f"{cents / 100:.2f} {curr} / mo"

    def __str__(self) -> str:
        return f"{self.name} ({self.monthly_display}, +{self.bonus_storage_gb} GiB)"


class SponsorshipProviderConfig(models.Model):
    """Admin-configurable external donation/sponsorship provider metadata (never stores secrets)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider_code = models.CharField(
        max_length=40,
        unique=True,
        help_text=_("Adapter code, e.g. opencollective, liberapay, stripe, kofi, or manual."),
    )
    display_name = models.CharField(max_length=100)
    donate_url = models.URLField(
        blank=True,
        validators=[URLValidator(schemes=["http", "https"])],
        help_text=_("Public http(s) donation or membership page URL shown on /support/."),
    )
    is_enabled = models.BooleanField(default=False)
    sort_order = models.PositiveSmallIntegerField(default=0)
    description = models.TextField(blank=True)
    webhook_secret_env_var = models.CharField(
        max_length=80,
        blank=True,
        help_text=_(
            "Name of the environment variable holding the webhook signing secret, "
            "e.g. SPONSORSHIP_WEBHOOK_SECRET_OPENCOLLECTIVE. Never store secrets in the database."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "display_name"]
        verbose_name = _("Sponsorship Provider")
        verbose_name_plural = _("Sponsorship Providers")

    def clean(self) -> None:
        super().clean()
        self.provider_code = (self.provider_code or "").strip().lower()
        self.webhook_secret_env_var = (self.webhook_secret_env_var or "").strip()

        if self.donate_url:
            parsed = urlparse(self.donate_url.strip())
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                raise ValidationError(
                    {"donate_url": _("Donate URL must be a valid http or https URL.")}
                )

        if self.webhook_secret_env_var and not WEBHOOK_SECRET_ENV_VAR_RE.match(
            self.webhook_secret_env_var
        ):
            raise ValidationError(
                {
                    "webhook_secret_env_var": _(
                        "Must match SPONSORSHIP_WEBHOOK_SECRET_<UPPERCASE_ALPHANUMERIC_UNDERSCORE>."
                    )
                }
            )

    def save(self, *args, **kwargs):
        self.provider_code = (self.provider_code or "").strip().lower()
        self.webhook_secret_env_var = (self.webhook_secret_env_var or "").strip()
        if self.webhook_secret_env_var and not WEBHOOK_SECRET_ENV_VAR_RE.match(
            self.webhook_secret_env_var
        ):
            raise ValidationError(
                {
                    "webhook_secret_env_var": _(
                        "Must match SPONSORSHIP_WEBHOOK_SECRET_<UPPERCASE_ALPHANUMERIC_UNDERSCORE>."
                    )
                }
            )
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        state = "enabled" if self.is_enabled else "disabled"
        return f"{self.display_name} ({self.provider_code}, {state})"


class UserSponsorship(models.Model):
    """Active, grace-period, cancelled, or expired sponsorship linked to a user."""

    STATUS_ACTIVE = "active"
    STATUS_GRACE = "grace_period"
    STATUS_CANCELLED = "cancelled"
    STATUS_EXPIRED = "expired"

    STATUS_CHOICES = [
        (STATUS_ACTIVE, _("Active")),
        (STATUS_GRACE, _("Grace Period")),
        (STATUS_CANCELLED, _("Cancelled")),
        (STATUS_EXPIRED, _("Expired")),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sponsorships",
    )
    tier = models.ForeignKey(
        SupporterTier,
        on_delete=models.PROTECT,
        related_name="sponsorships",
    )
    provider = models.CharField(max_length=40, db_index=True)
    external_id = models.CharField(max_length=160, blank=True, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
        db_index=True,
    )
    amount_cents = models.PositiveIntegerField(default=0)
    currency = models.CharField(max_length=8, default="EUR")
    started_at = models.DateTimeField(default=timezone.now)
    current_period_end = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-started_at", "-created_at"]
        verbose_name = _("User Sponsorship")
        verbose_name_plural = _("User Sponsorships")
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "external_id"],
                condition=~models.Q(external_id=""),
                name="uniq_sponsorship_provider_external_id",
            )
        ]
        indexes = [
            models.Index(fields=["user", "status"]),
            models.Index(fields=["provider", "status"]),
        ]

    def save(self, *args, **kwargs):
        self.provider = (self.provider or "manual").strip().lower()
        self.currency = ((self.currency or "EUR").strip().upper()[:8]) or "EUR"
        self.external_id = (self.external_id or "").strip()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.user} — {self.tier.name} ({self.get_status_display()}, {self.provider})"


class SponsorshipWebhookEvent(models.Model):
    """Idempotent audit ledger of incoming provider webhook payloads."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider = models.CharField(max_length=40, db_index=True)
    external_event_id = models.CharField(max_length=160, db_index=True)
    event_type = models.CharField(max_length=80, blank=True)
    payload = models.JSONField(default=dict)
    processed_ok = models.BooleanField(default=False)
    error_message = models.TextField(blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_at"]
        verbose_name = _("Sponsorship Webhook Event")
        verbose_name_plural = _("Sponsorship Webhook Events")
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "external_event_id"],
                name="uniq_sponsorship_webhook_provider_event",
            )
        ]

    def __str__(self) -> str:
        state = "ok" if self.processed_ok else "pending/error"
        return f"[{self.provider}] {self.event_type or 'event'} #{self.external_event_id} ({state})"
