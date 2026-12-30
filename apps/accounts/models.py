"""Models for the accounts app: custom User, UserBlock, email verification, TOTP 2FA, passkeys, and OAuth."""
from __future__ import annotations

import uuid
from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import DatabaseError, models
from django.urls import reverse
from django.utils import timezone

DEFAULT_STORAGE_QUOTA_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB


class User(AbstractUser):
    """Custom user model for Virtual Pipe Organ organists, curators, and staff."""

    ROLE_USER = "user"
    ROLE_SAMPLE_PRODUCER = "sample_producer"
    ROLE_STATS_VIEWER = "stats_viewer"
    ROLE_CURATOR = "curator"
    ROLE_MODERATOR = "moderator"
    ROLE_ADMIN = "admin"

    ROLE_CHOICES = [
        (ROLE_USER, "User"),
        (ROLE_SAMPLE_PRODUCER, "Sample Owner / Producer"),
        (ROLE_STATS_VIEWER, "Statistics Viewer"),
        (ROLE_CURATOR, "Curator"),
        (ROLE_MODERATOR, "Moderator"),
        (ROLE_ADMIN, "Admin"),
    ]

    TRUST_LEVEL_CHOICES = [
        (0, "TL0 - New"),
        (1, "TL1 - Member"),
        (2, "TL2 - Trusted"),
    ]

    LANGUAGE_CHOICES = [
        ("", "Default (English)"),
        ("en", "English"),
        ("de", "Deutsch"),
        ("fr", "Français"),
        ("nl", "Nederlands"),
        ("pl", "Polski"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True)
    email_verified = models.BooleanField(default=False)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    preferred_language = models.CharField(
        max_length=10,
        choices=LANGUAGE_CHOICES,
        blank=True,
        default="",
        help_text="Interface language preference. Defaults to English if unset.",
    )

    role = models.CharField(
        max_length=20,
        choices=ROLE_CHOICES,
        default=ROLE_USER,
        db_index=True,
    )
    trust_level = models.PositiveSmallIntegerField(
        default=0,
        choices=TRUST_LEVEL_CHOICES,
    )
    can_view_all_stats = models.BooleanField(
        default=False,
        help_text="Allows viewing platform-wide usage statistics for all recordings and sample sets (in addition to Moderators and Admins).",
    )

    bio = models.TextField(blank=True)
    location = models.CharField(max_length=120, blank=True)
    vpo_setup = models.TextField(
        blank=True,
        help_text="Virtual pipe organ console, audio interface, speakers/headphones, VPO software",
    )
    website_url = models.URLField(blank=True)
    youtube_url = models.URLField(blank=True)
    avatar = models.ImageField(upload_to="avatars/", blank=True, null=True)
    owned_sample_set_ids = models.JSONField(
        default=list,
        blank=True,
        help_text="Stored primary keys of owned catalog.SampleSet items when no separate M2M table is defined.",
    )

    profile_public_to_logged_in = models.BooleanField(default=True)
    profile_public_to_guests = models.BooleanField(default=False)

    storage_quota_bytes = models.BigIntegerField(default=DEFAULT_STORAGE_QUOTA_BYTES)
    supporter_bonus_quota_bytes = models.BigIntegerField(
        default=0,
        help_text="Extra storage quota granted by active non-profit supporter tier.",
    )
    storage_used_bytes = models.BigIntegerField(default=0)

    is_banned = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-date_joined"]
        indexes = [
            models.Index(fields=["role", "trust_level"]),
            models.Index(fields=["is_banned", "deleted_at"]),
        ]

    def __str__(self) -> str:
        return self.username

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        updated_fields_set = set(update_fields) if update_fields is not None else None

        if self.is_banned or self.deleted_at is not None:
            self.is_active = False
            if updated_fields_set is not None:
                updated_fields_set.add("is_active")

        email_changed = False
        if (
            not self._state.adding
            and self.pk is not None
            and (updated_fields_set is None or "email" in updated_fields_set)
        ):
            try:
                old_email = (
                    User.objects.filter(pk=self.pk).values_list("email", flat=True).first()
                )
            except DatabaseError:
                old_email = None
            if (
                old_email is not None
                and (old_email or "").strip().lower() != (self.email or "").strip().lower()
            ):
                email_changed = True
                self.email_verified = False
                self.email_verified_at = None
                if updated_fields_set is not None:
                    updated_fields_set.add("email_verified")
                    updated_fields_set.add("email_verified_at")

        if updated_fields_set is not None:
            kwargs["update_fields"] = list(updated_fields_set)

        super().save(*args, **kwargs)

        if email_changed:
            now = timezone.now()
            try:
                EmailVerificationToken.objects.filter(
                    user_id=self.pk,
                    used_at__isnull=True,
                ).update(used_at=now, expires_at=now)
            except DatabaseError:
                pass

    def get_absolute_url(self) -> str:
        return reverse("accounts:profile", kwargs={"username": self.username})

    @property
    def is_sample_producer(self) -> bool:
        return (
            self.role
            in (
                self.ROLE_SAMPLE_PRODUCER,
                self.ROLE_CURATOR,
                self.ROLE_MODERATOR,
                self.ROLE_ADMIN,
            )
            or self.is_staff
            or self.is_superuser
        )

    @property
    def has_totp_2fa(self) -> bool:
        try:
            device = self.totp_device
        except ObjectDoesNotExist:
            return False
        return bool(device.is_confirmed)

    @property
    def is_curator(self) -> bool:
        return self.role in (self.ROLE_CURATOR, self.ROLE_MODERATOR, self.ROLE_ADMIN) or self.is_superuser

    @property
    def is_moderator(self) -> bool:
        return self.role in (self.ROLE_MODERATOR, self.ROLE_ADMIN) or self.is_superuser

    @property
    def is_site_admin(self) -> bool:
        return self.role == self.ROLE_ADMIN or self.is_superuser

    @property
    def has_stats_visibility(self) -> bool:
        return (
            self.role in (self.ROLE_STATS_VIEWER, self.ROLE_MODERATOR, self.ROLE_ADMIN)
            or self.can_view_all_stats
            or self.is_staff
            or self.is_superuser
        )

    @property
    def can_post_external_links(self) -> bool:
        return self.trust_level >= 1 or self.is_moderator

    @property
    def can_flag_content(self) -> bool:
        return self.trust_level >= 1 or self.is_moderator

    @property
    def display_name(self) -> str:
        if self.deleted_at:
            return "[deleted]"
        return self.get_full_name().strip() or self.username

    @property
    def remaining_quota_bytes(self) -> int:
        return max(0, self.storage_quota_bytes - self.storage_used_bytes)

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    @property
    def storage_used_percent(self) -> float:
        if self.storage_quota_bytes <= 0:
            return 100.0
        pct = round((self.storage_used_bytes / self.storage_quota_bytes) * 100.0, 1)
        return max(0.0, min(100.0, pct))

    @property
    def active_supporter_tier(self):
        """Return the highest active/grace-period SupporterTier for this user (cached per instance)."""
        if hasattr(self, "_cached_supporter_tier"):
            return self._cached_supporter_tier
        if not self.pk or self.deleted_at is not None or self.is_banned:
            self._cached_supporter_tier = None
            return None
        try:
            UserSponsorship = apps.get_model("sponsorships", "UserSponsorship")
        except LookupError:
            self._cached_supporter_tier = None
            return None

        grace_days = max(0, int(getattr(settings, "SPONSORSHIP_GRACE_PERIOD_DAYS", 7) or 0))
        cutoff = timezone.now() - timedelta(days=grace_days)
        try:
            sponsorship = (
                UserSponsorship.objects.select_related("tier")
                .filter(
                    user=self,
                    status__in=(UserSponsorship.STATUS_ACTIVE, UserSponsorship.STATUS_GRACE),
                    tier__is_active=True,
                )
                .filter(
                    models.Q(current_period_end__isnull=True)
                    | models.Q(current_period_end__gte=cutoff)
                )
                .order_by(
                    "-tier__min_monthly_cents",
                    "-tier__bonus_storage_gb",
                    "-tier__sort_order",
                )
                .first()
            )
        except DatabaseError:
            self._cached_supporter_tier = None
            return None

        tier = sponsorship.tier if sponsorship is not None else None
        self._cached_supporter_tier = tier
        return tier


class UserBlock(models.Model):
    """Directed user block for DMs and community safety."""

    blocker = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="blocking",
    )
    blocked = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="blocked_by",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = (("blocker", "blocked"),)
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["blocker", "blocked"]),
        ]

    def clean(self) -> None:
        super().clean()
        if self.blocker_id and self.blocked_id and self.blocker_id == self.blocked_id:
            raise ValidationError("You cannot block yourself.")

    def __str__(self) -> str:
        return f"{self.blocker.username} blocked {self.blocked.username}"


class EmailVerificationToken(models.Model):
    """Single-use, SHA-256 hashed email verification token."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="email_verification_tokens",
    )
    email = models.EmailField()
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "used_at"]),
            models.Index(fields=["expires_at"]),
        ]

    def __str__(self) -> str:
        return f"EmailVerificationToken({self.user_id}, {self.email})"


class UserTOTPDevice(models.Model):
    """TOTP 2FA authenticator device with encrypted secret and replay protection."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="totp_device",
    )
    secret_encrypted = models.CharField(max_length=255)
    is_confirmed = models.BooleanField(default=False)
    last_used_timestep = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        status = "confirmed" if self.is_confirmed else "pending"
        return f"TOTPDevice({self.user_id}, {status})"


class UserRecoveryCode(models.Model):
    """Single-use PBKDF2-hashed 2FA recovery code."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="recovery_codes",
    )
    code_hash = models.CharField(max_length=128)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["user", "used_at"]),
        ]

    def __str__(self) -> str:
        state = "used" if self.used_at else "active"
        return f"RecoveryCode({self.user_id}, {state})"


class UserPasskey(models.Model):
    """Registered WebAuthn / FIDO2 passkey credential for passwordless login."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="passkeys",
    )
    name = models.CharField(max_length=120)
    credential_id = models.CharField(max_length=512, unique=True)
    public_key = models.TextField()
    sign_count = models.BigIntegerField(default=0)
    transports = models.JSONField(default=list, blank=True)
    aaguid = models.CharField(max_length=64, blank=True)
    backed_up = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"Passkey({self.user_id}, {self.name})"


class SocialAccount(models.Model):
    """Linked external OAuth 2.0 / OIDC identity for a user account."""

    PROVIDER_GOOGLE = "google"
    PROVIDER_GITHUB = "github"
    PROVIDER_OIDC = "oidc"

    PROVIDER_CHOICES = [
        (PROVIDER_GOOGLE, "Google"),
        (PROVIDER_GITHUB, "GitHub"),
        (PROVIDER_OIDC, "OpenID Connect"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="social_accounts",
    )
    provider = models.CharField(max_length=32, choices=PROVIDER_CHOICES)
    provider_uid = models.CharField(max_length=255)
    email = models.EmailField(blank=True)
    display_name = models.CharField(max_length=200, blank=True)
    extra_data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_login_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "provider_uid"],
                name="uniq_social_provider_uid",
            )
        ]
        indexes = [
            models.Index(fields=["user", "provider"]),
        ]

    def __str__(self) -> str:
        return f"SocialAccount({self.provider}:{self.provider_uid} -> {self.user_id})"
