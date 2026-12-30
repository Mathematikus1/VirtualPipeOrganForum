"""Service layer for tier resolution, storage quota synchronization, and webhook processing."""
from __future__ import annotations

import hashlib
import logging
import os
import uuid
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _

from apps.core.models import AuditLog, SiteConfig
from apps.interactions.models import Notification
from apps.interactions.services import notify
from apps.sponsorships.models import (
    GIB,
    WEBHOOK_SECRET_ENV_VAR_RE,
    SponsorshipProviderConfig,
    SponsorshipWebhookEvent,
    SupporterTier,
    UserSponsorship,
)
from apps.sponsorships.providers import NormalizedSponsorshipEvent, get_provider

logger = logging.getLogger(__name__)

SENSITIVE_PAYLOAD_KEYS = frozenset({"verification_token", "secret", "token", "signature"})


def get_grace_period_days() -> int:
    """Return configured sponsorship renewal grace period in days."""
    return max(0, int(getattr(settings, "SPONSORSHIP_GRACE_PERIOD_DAYS", 7) or 0))


def _sanitize_payload_for_storage(payload: dict[str, Any]) -> dict[str, Any]:
    """Strip sensitive verification tokens before persisting webhook payloads."""
    sanitized: dict[str, Any] = {}
    for key, value in payload.items():
        if str(key).lower() in SENSITIVE_PAYLOAD_KEYS:
            sanitized[key] = "[redacted]"
        elif isinstance(value, dict):
            sanitized[key] = _sanitize_payload_for_storage(value)
        else:
            sanitized[key] = value
    return sanitized


def resolve_tier_for_event(event: NormalizedSponsorshipEvent) -> SupporterTier | None:
    """Resolve an active SupporterTier, strictly verifying currency and minimum amount."""
    amount_cents = max(0, int(event.amount_cents or 0))
    if amount_cents <= 0:
        return None

    currency = (event.currency or "EUR").strip().upper()[:8]
    if not currency:
        return None

    eligible_tiers = SupporterTier.objects.filter(
        is_active=True,
        currency__iexact=currency,
        min_monthly_cents__lte=amount_cents,
    )

    hint = (event.tier_slug_hint or "").strip()
    if hint:
        slug_candidate = slugify(hint)
        by_hint = eligible_tiers.filter(
            Q(slug__iexact=hint) | Q(slug__iexact=slug_candidate) | Q(name__iexact=hint)
        ).first()
        if by_hint is not None:
            return by_hint

    return (
        eligible_tiers.order_by("-min_monthly_cents", "-bonus_storage_gb", "-sort_order")
        .first()
    )


def get_highest_active_sponsorship(user) -> UserSponsorship | None:
    """Return the user's highest-tier active or within-grace-period UserSponsorship."""
    if user is None or not getattr(user, "pk", None):
        return None
    if getattr(user, "deleted_at", None) is not None or getattr(user, "is_banned", False):
        return None

    cutoff = timezone.now() - timedelta(days=get_grace_period_days())
    return (
        UserSponsorship.objects.select_related("tier")
        .filter(
            user=user,
            status__in=(UserSponsorship.STATUS_ACTIVE, UserSponsorship.STATUS_GRACE),
            tier__is_active=True,
        )
        .filter(Q(current_period_end__isnull=True) | Q(current_period_end__gte=cutoff))
        .order_by("-tier__min_monthly_cents", "-tier__bonus_storage_gb", "-tier__sort_order")
        .first()
    )


def _get_min_base_quota_bytes() -> int:
    """Return the platform base user quota floor from SiteConfig (default 5 GiB)."""
    try:
        site_cfg = SiteConfig.get_solo()
        gb = max(1, int(site_cfg.default_user_quota_gb or 5))
        return gb * GIB
    except DatabaseError:
        return 5 * GIB


def sync_user_supporter_benefits(user, *, actor=None, request=None) -> SupporterTier | None:
    """Atomically synchronize a user's supporter bonus quota and cached active tier.

    Adjusts ``storage_quota_bytes`` by ``new_bonus - old_bonus`` clamped at or above the
    platform base quota. Never deletes any existing recordings if quota decreases.
    """
    if user is None or not getattr(user, "pk", None):
        return None

    User = get_user_model()
    min_base_quota = _get_min_base_quota_bytes()

    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        active_sponsorship = get_highest_active_sponsorship(locked_user)
        tier = active_sponsorship.tier if active_sponsorship is not None else None

        old_bonus = int(locked_user.supporter_bonus_quota_bytes or 0)
        new_bonus = tier.bonus_storage_bytes if tier is not None else 0
        delta = new_bonus - old_bonus

        old_quota = int(locked_user.storage_quota_bytes or min_base_quota)
        new_quota = max(min_base_quota, old_quota + delta)

        if new_bonus != old_bonus or new_quota != old_quota:
            locked_user.supporter_bonus_quota_bytes = new_bonus
            locked_user.storage_quota_bytes = new_quota
            locked_user.save(update_fields=["supporter_bonus_quota_bytes", "storage_quota_bytes"])

            tier_label = tier.name if tier is not None else "None"
            AuditLog.record(
                actor=actor,
                action="sponsorship.quota_synced",
                target_type="user",
                target_id=locked_user.pk,
                summary=(
                    f"Updated supporter bonus storage for {locked_user.username}: "
                    f"tier={tier_label}, bonus {old_bonus} -> {new_bonus} bytes, "
                    f"total quota {old_quota} -> {new_quota} bytes."
                ),
                metadata={
                    "tier_slug": tier.slug if tier is not None else "",
                    "tier_name": tier.name if tier is not None else "",
                    "old_bonus_bytes": old_bonus,
                    "new_bonus_bytes": new_bonus,
                    "old_quota_bytes": old_quota,
                    "new_quota_bytes": new_quota,
                },
                request=request,
            )

        # Keep caller's in-memory User instance consistent and clear stale tier cache
        user.supporter_bonus_quota_bytes = locked_user.supporter_bonus_quota_bytes
        user.storage_quota_bytes = locked_user.storage_quota_bytes
        if hasattr(user, "_cached_supporter_tier"):
            delattr(user, "_cached_supporter_tier")
        user._cached_supporter_tier = tier

    return tier


def _resolve_webhook_secret(provider_code: str) -> str:
    """Resolve webhook signing secret from configured env var or settings map (never DB)."""
    config = SponsorshipProviderConfig.objects.filter(provider_code=provider_code).first()
    if config is not None and config.webhook_secret_env_var:
        env_var_name = config.webhook_secret_env_var.strip()
        if not WEBHOOK_SECRET_ENV_VAR_RE.match(env_var_name):
            logger.warning(
                "Refusing disallowed webhook_secret_env_var %r for provider '%s'.",
                env_var_name,
                provider_code,
            )
            return ""
        env_secret = os.getenv(env_var_name, "").strip()
        if env_secret:
            return env_secret

    secrets_map = getattr(settings, "SPONSORSHIP_WEBHOOK_SECRETS", None) or {}
    if isinstance(secrets_map, dict):
        fallback_secret = str(secrets_map.get(provider_code, "") or "").strip()
        if fallback_secret:
            return fallback_secret

    return ""


def _resolve_user_for_event(event: NormalizedSponsorshipEvent):
    """Resolve an active, non-deleted, non-banned User by UUID hint or case-insensitive email."""
    User = get_user_model()
    active_users = User.objects.filter(
        is_active=True,
        is_banned=False,
        deleted_at__isnull=True,
    )

    user_hint = (event.user_id_hint or "").strip()
    if user_hint:
        try:
            parsed_uuid = uuid.UUID(user_hint)
            matched = active_users.filter(pk=parsed_uuid).first()
            if matched is not None:
                return matched
        except (ValueError, TypeError):
            pass

    email = (event.email or "").strip()
    if email:
        matched = active_users.filter(email__iexact=email).first()
        if matched is not None:
            return matched

    return None


def process_webhook_event(provider_code: str, request) -> tuple[int, dict[str, Any]]:
    """Verify, deduplicate, and apply a provider webhook event inside a transaction."""
    code = (provider_code or "").strip().lower()
    adapter = get_provider(code)
    if adapter is None:
        return 404, {"ok": False, "error": "Unknown sponsorship provider."}

    if code == "manual":
        return 403, {"ok": False, "error": "Manual sponsorships do not accept webhooks."}

    secret = _resolve_webhook_secret(code)
    if not secret:
        logger.warning("Sponsorship webhook rejected: no signing secret configured for '%s'.", code)
        return 503, {"ok": False, "error": "Webhook signing secret is not configured for this provider."}

    if not adapter.verify_signature(request, secret):
        logger.warning("Sponsorship webhook rejected: invalid signature for '%s'.", code)
        return 403, {"ok": False, "error": "Invalid webhook signature."}

    try:
        payload = adapter.extract_payload(request)
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}

    try:
        event = adapter.parse_event(request, payload)
    except Exception:
        logger.exception("Failed parsing sponsorship webhook payload for '%s'.", code)
        return 400, {"ok": False, "error": "Unable to parse webhook event payload."}

    external_event_id = (event.event_id or "").strip()
    if not external_event_id:
        raw_body = getattr(request, "body", b"") or b""
        digest = hashlib.sha256(raw_body).hexdigest()
        external_event_id = f"sha256:{digest}"
    elif len(external_event_id) > 160:
        digest = hashlib.sha256(external_event_id.encode("utf-8")).hexdigest()
        external_event_id = f"sha256:{digest}"

    sanitized_payload = _sanitize_payload_for_storage(payload)
    ext_id = (event.external_id or "").strip()[:160]

    with transaction.atomic():
        webhook_event, created = SponsorshipWebhookEvent.objects.select_for_update().get_or_create(
            provider=code,
            external_event_id=external_event_id,
            defaults={
                "event_type": (event.event_type or "")[:80],
                "payload": sanitized_payload,
                "processed_ok": False,
            },
        )
        if not created and webhook_event.processed_ok:
            return 200, {"ok": True, "duplicate": True, "event_id": external_event_id}

        if event.action == "ignore":
            webhook_event.processed_ok = True
            webhook_event.error_message = ""
            webhook_event.save(update_fields=["processed_ok", "error_message"])
            return 200, {"ok": True, "ignored": True, "event_id": external_event_id}

        user = _resolve_user_for_event(event)
        existing_by_ext = None
        if ext_id:
            existing_by_ext = (
                UserSponsorship.objects.select_related("user", "tier")
                .filter(provider=code, external_id=ext_id)
                .first()
            )
            if user is None and existing_by_ext is not None:
                candidate = existing_by_ext.user
                if (
                    candidate.is_active
                    and not candidate.is_banned
                    and candidate.deleted_at is None
                ):
                    user = candidate

        if user is None:
            webhook_event.processed_ok = False
            webhook_event.error_message = "No matching active user account found."
            webhook_event.save(update_fields=["processed_ok", "error_message"])
            return 202, {
                "ok": True,
                "matched": False,
                "detail": "No matching active user account found; event logged for review.",
            }

        if existing_by_ext is not None and existing_by_ext.user_id != user.pk:
            logger.warning(
                "Sponsorship webhook user mismatch for provider='%s' external_id='%s' "
                "(existing user=%s, event user=%s); refusing reassignment/action.",
                code,
                ext_id,
                existing_by_ext.user_id,
                user.pk,
            )
            webhook_event.processed_ok = False
            webhook_event.error_message = (
                "Sponsorship external_id belongs to a different user; manual review required."
            )
            webhook_event.save(update_fields=["processed_ok", "error_message"])
            return 202, {
                "ok": True,
                "matched": False,
                "detail": "Sponsorship belongs to a different user; event logged for manual review.",
            }

        should_notify_activation = False
        activated_tier: SupporterTier | None = None

        if event.action in ("activate", "renew"):
            tier = resolve_tier_for_event(event)
            if (
                tier is None
                and event.action == "renew"
                and existing_by_ext is not None
                and existing_by_ext.tier.is_active
                and int(event.amount_cents or 0) == 0
            ):
                tier = existing_by_ext.tier
            if tier is None:
                webhook_event.processed_ok = False
                webhook_event.error_message = "No matching active SupporterTier found."
                webhook_event.save(update_fields=["processed_ok", "error_message"])
                return 202, {
                    "ok": True,
                    "matched": False,
                    "detail": "No matching active supporter tier found for this contribution.",
                }

            sponsorship = existing_by_ext
            if sponsorship is None and not ext_id:
                sponsorship = (
                    UserSponsorship.objects.filter(
                        user=user,
                        provider=code,
                        external_id="",
                        status__in=(UserSponsorship.STATUS_ACTIVE, UserSponsorship.STATUS_GRACE),
                    )
                    .order_by("-started_at")
                    .first()
                )

            safe_currency = ((event.currency or tier.currency or "EUR").strip().upper()[:8]) or "EUR"

            if sponsorship is None:
                UserSponsorship.objects.create(
                    user=user,
                    tier=tier,
                    provider=code,
                    external_id=ext_id,
                    status=UserSponsorship.STATUS_ACTIVE,
                    amount_cents=max(0, int(event.amount_cents or 0)),
                    currency=safe_currency,
                    started_at=timezone.now(),
                    current_period_end=event.period_end,
                    cancelled_at=None,
                    metadata=event.raw_metadata if isinstance(event.raw_metadata, dict) else {},
                )
                should_notify_activation = True
                activated_tier = tier
            else:
                was_inactive = sponsorship.status not in (
                    UserSponsorship.STATUS_ACTIVE,
                    UserSponsorship.STATUS_GRACE,
                )
                sponsorship.tier = tier
                sponsorship.status = UserSponsorship.STATUS_ACTIVE
                if event.amount_cents > 0:
                    sponsorship.amount_cents = int(event.amount_cents)
                if event.currency:
                    sponsorship.currency = safe_currency
                if event.period_end is not None:
                    sponsorship.current_period_end = event.period_end
                sponsorship.cancelled_at = None
                if isinstance(event.raw_metadata, dict) and event.raw_metadata:
                    existing_meta = (
                        sponsorship.metadata if isinstance(sponsorship.metadata, dict) else {}
                    )
                    merged_meta = dict(existing_meta)
                    merged_meta.update(event.raw_metadata)
                    sponsorship.metadata = merged_meta
                sponsorship.save()
                if event.action == "activate" or was_inactive:
                    should_notify_activation = True
                    activated_tier = tier

            sync_user_supporter_benefits(user, actor=None, request=request)

        elif event.action in ("cancel", "expire"):
            target_sponsorship = existing_by_ext
            if target_sponsorship is None and not ext_id:
                candidates = list(
                    UserSponsorship.objects.filter(
                        user=user,
                        provider=code,
                        amount_cents=max(0, int(event.amount_cents or 0)),
                        status__in=(UserSponsorship.STATUS_ACTIVE, UserSponsorship.STATUS_GRACE),
                    )[:2]
                )
                if len(candidates) == 1:
                    target_sponsorship = candidates[0]

            if target_sponsorship is None:
                logger.warning(
                    "Sponsorship webhook %s for provider='%s' user=%s external_id=%r had no unambiguous matching sponsorship.",
                    event.action,
                    code,
                    user.pk,
                    ext_id,
                )
                webhook_event.processed_ok = False
                webhook_event.error_message = (
                    "No matching active sponsorship found for cancellation/expiration; manual review required."
                )
                webhook_event.save(update_fields=["processed_ok", "error_message"])
                return 202, {
                    "ok": True,
                    "matched": False,
                    "detail": "No matching active sponsorship found; event logged for manual review.",
                }

            if event.action == "cancel":
                now = timezone.now()
                target_sponsorship.status = UserSponsorship.STATUS_CANCELLED
                target_sponsorship.cancelled_at = now
                if event.period_end is not None:
                    target_sponsorship.current_period_end = event.period_end
                target_sponsorship.save(
                    update_fields=["status", "cancelled_at", "current_period_end", "updated_at"]
                )
            else:
                target_sponsorship.status = UserSponsorship.STATUS_EXPIRED
                target_sponsorship.save(update_fields=["status", "updated_at"])

            sync_user_supporter_benefits(user, actor=None, request=request)

        webhook_event.processed_ok = True
        webhook_event.error_message = ""
        webhook_event.save(update_fields=["processed_ok", "error_message"])

    if should_notify_activation and activated_tier is not None:
        try:
            site_name = getattr(settings, "SITE_NAME", "Virtual Pipe Organ")
            notify(
                recipient=user,
                kind=Notification.KIND_SYSTEM,
                title=_("Thank you for supporting %(site)s!") % {"site": site_name},
                message=_(
                    "Your %(tier)s supporter tier is now active (+%(gb)s GiB bonus storage quota)."
                )
                % {"tier": activated_tier.name, "gb": activated_tier.bonus_storage_gb},
                link_url="/support/",
                actor=None,
            )
        except Exception:
            logger.exception(
                "Failed sending sponsorship activation notification to user %s",
                user.pk,
            )

    return 200, {
        "ok": True,
        "action": event.action,
        "event_id": external_event_id,
    }
