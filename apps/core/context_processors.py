"""Global template context processor for site configuration, antispam, and badges."""
from __future__ import annotations

from django.apps import apps
from django.conf import settings
from django.db import DatabaseError
from django.utils import translation

from apps.core.antispam import (
    active_captcha_backend,
    generate_form_token,
    get_turnstile_site_key,
)
from apps.core.models import ModerationItem, SiteConfig


def user_is_moderator(user) -> bool:
    try:
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
            return True
        if getattr(user, "is_moderator", False):
            return True
        role = getattr(user, "role", "")
        return role in ("moderator", "admin")
    except DatabaseError:
        return False


def _safe_unread_count(app_label: str, model_name: str, user) -> int:
    try:
        model = apps.get_model(app_label, model_name)
    except LookupError:
        return 0

    field_names = {f.name for f in model._meta.get_fields() if hasattr(f, "name")}
    user_field = None
    for candidate in ("recipient", "user", "to_user"):
        if candidate in field_names:
            user_field = candidate
            break
    if not user_field:
        return 0

    filters = {user_field: user}
    if "is_read" in field_names:
        filters["is_read"] = False
    elif "read_at" in field_names:
        filters["read_at__isnull"] = True
    else:
        return 0

    if "deleted_at" in field_names:
        filters["deleted_at__isnull"] = True

    try:
        return model.objects.filter(**filters).count()
    except DatabaseError:
        return 0


def site_context(request) -> dict:
    try:
        site_config = SiteConfig.get_solo()
    except DatabaseError:
        site_config = SiteConfig()

    try:
        user = getattr(request, "user", None)
        is_auth = bool(user is not None and getattr(user, "is_authenticated", False))
    except DatabaseError:
        user = None
        is_auth = False

    is_mod = user_is_moderator(user) if is_auth else False

    unread_notification_count = 0
    unread_dm_count = 0
    pending_moderation_count = 0
    has_stats_visibility = False
    is_sample_producer = False

    if is_auth:
        unread_notification_count = _safe_unread_count("interactions", "Notification", user)
        unread_dm_count = _safe_unread_count("interactions", "DirectMessage", user)
        try:
            has_stats_visibility = bool(getattr(user, "has_stats_visibility", False))
            is_sample_producer = bool(getattr(user, "is_sample_producer", False))
        except DatabaseError:
            has_stats_visibility = False
            is_sample_producer = False
        if is_mod:
            try:
                pending_moderation_count = ModerationItem.objects.filter(
                    status=ModerationItem.Status.PENDING
                ).count()
            except DatabaseError:
                pending_moderation_count = 0

    return {
        "site_config": site_config,
        "captcha_backend": active_captcha_backend(),
        "turnstile_site_key": get_turnstile_site_key(),
        "form_timing_token": generate_form_token(),
        "unread_notification_count": unread_notification_count,
        "unread_dm_count": unread_dm_count,
        "pending_moderation_count": pending_moderation_count,
        "is_moderator": is_mod,
        "has_stats_visibility": has_stats_visibility,
        "is_sample_producer": is_sample_producer,
        "available_languages": list(getattr(settings, "LANGUAGES", [("en", "English")])),
        "current_language": getattr(request, "LANGUAGE_CODE", None)
        or translation.get_language()
        or getattr(settings, "LANGUAGE_CODE", "en"),
    }
