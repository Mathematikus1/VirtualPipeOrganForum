"""Core views: ALTCHA challenge, moderation queue, audit log, and content flagging."""
from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from apps.core.antispam import check_rate_limit, create_altcha_challenge
from apps.core.context_processors import user_is_moderator
from apps.core.models import AuditLog, ModerationItem
from apps.core.moderation_service import (
    resolve_moderation_item,
    resolve_target_object,
    resolve_target_owner,
    restore_user_from_nuke,
    safe_spam_nuke,
)

ALLOWED_FLAG_TYPES = {
    ModerationItem.TargetType.RECORDING,
    ModerationItem.TargetType.FORUM_POST,
    ModerationItem.TargetType.SAMPLE_SET,
}


def _require_moderator(user) -> None:
    if not user_is_moderator(user):
        raise PermissionDenied(_("Moderator or administrator access is required."))


def _require_staff(user) -> None:
    if not (user.is_authenticated and (user.is_staff or user.is_superuser)):
        raise PermissionDenied(_("Staff or administrator access is required."))


def _user_can_flag(user) -> bool:
    if not user.is_authenticated:
        return False
    if user_is_moderator(user):
        return True
    trust_level = getattr(user, "trust_level", 0)
    return int(trust_level) >= 1


def _wants_json(request) -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in (request.headers.get("Accept") or "")
    )


def _safe_back_url(request, fallback: str = "/") -> str:
    """Validate next/Referer redirect URLs against the current host and scheme."""
    candidate = (request.POST.get("next") or request.META.get("HTTP_REFERER") or "").strip()
    if candidate and url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return fallback


def _is_privileged_account(user) -> bool:
    if user is None:
        return False
    return bool(
        getattr(user, "is_superuser", False)
        or getattr(user, "is_staff", False)
        or getattr(user, "is_site_admin", False)
        or getattr(user, "is_moderator", False)
        or getattr(user, "role", "") in ("moderator", "admin")
    )


def _can_nuke_target(actor, target) -> bool:
    if actor is None or target is None:
        return False
    if target.pk == actor.pk:
        return False
    if getattr(target, "is_superuser", False):
        return False
    if _is_privileged_account(target) and not getattr(actor, "is_superuser", False):
        return False
    return True


def _can_restore_target(actor, target) -> bool:
    if actor is None or target is None:
        return False
    if _is_privileged_account(target):
        return bool(
            getattr(actor, "is_superuser", False)
            or getattr(actor, "is_site_admin", False)
        )
    return user_is_moderator(actor)


def _describe_target(target_type: str, target_obj) -> tuple[str, str | None]:
    """Return a concise human-readable label and optional URL for a moderation target."""
    if target_obj is None:
        return _("(Target removed or unavailable)"), None

    label = (
        getattr(target_obj, "title", None)
        or getattr(target_obj, "name", None)
        or getattr(target_obj, "username", None)
        or (getattr(target_obj, "body", "")[:90] if hasattr(target_obj, "body") else None)
        or str(target_obj)
    )
    url = None
    get_url = getattr(target_obj, "get_absolute_url", None)
    if callable(get_url):
        try:
            url = get_url()
        except Exception:
            url = None
    return label, url


@require_GET
@never_cache
def healthz_view(request):
    """Lightweight liveness check for containers and reverse proxies."""
    return HttpResponse("ok", content_type="text/plain")


@require_GET
@never_cache
def altcha_challenge_view(request):
    """Issue a fresh ALTCHA SHA-256 Proof-of-Work challenge."""
    challenge = create_altcha_challenge()
    response = JsonResponse(challenge)
    response["Cache-Control"] = "no-store"
    return response


@login_required
@require_GET
def moderation_queue_view(request):
    """Moderator and Admin queue for reviewing holds, flags, and spam."""
    _require_moderator(request.user)

    status_filter = request.GET.get("status", ModerationItem.Status.PENDING).strip().lower()
    valid_statuses = {c[0] for c in ModerationItem.Status.choices} | {"all"}
    if status_filter not in valid_statuses:
        status_filter = ModerationItem.Status.PENDING

    qs = ModerationItem.objects.select_related("reported_by", "resolved_by")
    if status_filter != "all":
        qs = qs.filter(status=status_filter)

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    enriched_items = []
    for item in page_obj.object_list:
        target_obj = resolve_target_object(item.target_type, item.target_id)
        target_owner = resolve_target_owner(item.target_type, target_obj)
        target_label, target_url = _describe_target(item.target_type, target_obj)
        enriched_items.append(
            {
                "item": item,
                "target_obj": target_obj,
                "target_owner": target_owner,
                "target_label": target_label,
                "target_url": target_url,
                "can_nuke_owner": _can_nuke_target(request.user, target_owner),
            }
        )

    counts = {
        "pending": ModerationItem.objects.filter(status=ModerationItem.Status.PENDING).count(),
        "approved": ModerationItem.objects.filter(status=ModerationItem.Status.APPROVED).count(),
        "rejected": ModerationItem.objects.filter(status=ModerationItem.Status.REJECTED).count(),
    }

    User = get_user_model()
    banned_users = []
    user_field_names = {f.name for f in User._meta.get_fields() if hasattr(f, "name")}
    if "is_banned" in user_field_names:
        banned_users = list(User.objects.filter(is_banned=True).order_by("-pk")[:15])

    return render(
        request,
        "core/moderation_queue.html",
        {
            "status_filter": status_filter,
            "page_obj": page_obj,
            "enriched_items": enriched_items,
            "counts": counts,
            "banned_users": banned_users,
        },
    )


@login_required
@require_POST
def moderation_resolve_view(request, item_id):
    """Approve, reject, or safe-spam-nuke a moderation queue item."""
    _require_moderator(request.user)
    item = get_object_or_404(ModerationItem, pk=item_id)

    action = (request.POST.get("action") or "").strip().lower()
    note = (request.POST.get("resolution_note") or "").strip()

    if action == "approve":
        resolve_moderation_item(request.user, item, approve=True, note=note, request=request)
        messages.success(
            request,
            _("Approved %(target_type)s (%(target_id)s).")
            % {"target_type": item.get_target_type_display(), "target_id": item.target_id},
        )
    elif action == "reject":
        resolve_moderation_item(request.user, item, approve=False, note=note, request=request)
        messages.warning(
            request,
            _("Rejected %(target_type)s (%(target_id)s).")
            % {"target_type": item.get_target_type_display(), "target_id": item.target_id},
        )
    elif action == "nuke":
        target_obj = resolve_target_object(item.target_type, item.target_id)
        owner = resolve_target_owner(item.target_type, target_obj)
        if owner is not None and not _can_nuke_target(request.user, owner):
            raise PermissionDenied(
                _("You do not have permission to spam-nuke this privileged account.")
            )
        resolve_moderation_item(
            request.user,
            item,
            approve=False,
            note=note or "Resolved via Safe Spam Nuke",
            request=request,
        )
        if owner is None:
            messages.warning(request, _("Item rejected, but no target account could be found to nuke."))
        else:
            counts = safe_spam_nuke(
                request.user,
                owner,
                reason=note or item.details or f"Moderation item {item.id}",
                request=request,
            )
            messages.warning(
                request,
                _(
                    "Safe Spam Nuke applied to '%(username)s': "
                    "%(recordings)s recordings, "
                    "%(posts)s posts soft-deleted; "
                    "media retained for %(retention_days)s days."
                )
                % {
                    "username": counts["username"],
                    "recordings": counts["recordings_soft_deleted"],
                    "posts": counts["forum_posts_soft_deleted"],
                    "retention_days": counts["retention_days"],
                },
            )
    else:
        messages.error(request, _("Invalid moderation action."))

    return redirect("core:moderation_queue")


@login_required
@require_POST
def moderation_nuke_user_view(request, user_id):
    """Directly apply Safe Spam Nuke to a user account."""
    _require_moderator(request.user)
    User = get_user_model()
    target_user = get_object_or_404(User, pk=user_id)

    if not _can_nuke_target(request.user, target_user):
        raise PermissionDenied(
            _("You do not have permission to spam-nuke this privileged account.")
        )

    reason = (request.POST.get("reason") or "Spam / abuse").strip()
    counts = safe_spam_nuke(request.user, target_user, reason=reason, request=request)
    messages.warning(
        request,
        _(
            "Safe Spam Nuke executed on '%(username)s'. "
            "Media purge scheduled in %(retention_days)s days."
        )
        % {
            "username": counts["username"],
            "retention_days": counts["retention_days"],
        },
    )
    return redirect("core:moderation_queue")


@login_required
@require_POST
def moderation_restore_user_view(request, user_id):
    """Restore a mistakenly nuked user and their soft-deleted content."""
    _require_moderator(request.user)
    User = get_user_model()
    target_user = get_object_or_404(User, pk=user_id)

    if not _can_restore_target(request.user, target_user):
        raise PermissionDenied(
            _("Only a superuser or site administrator may restore staff or moderator accounts.")
        )

    counts = restore_user_from_nuke(request.user, target_user, request=request)
    messages.success(
        request,
        _(
            "Restored '%(username)s' (%(recordings)s recordings, "
            "%(posts)s posts, %(media_assets)s media assets)."
        )
        % {
            "username": counts["username"],
            "recordings": counts["recordings_restored"],
            "posts": counts["forum_posts_restored"],
            "media_assets": counts["media_assets_restored"],
        },
    )
    return redirect("core:moderation_queue")


@login_required
@require_GET
def audit_log_view(request):
    """Staff/Admin viewer for immutable governance AuditLog entries."""
    _require_staff(request.user)

    action_filter = (request.GET.get("action") or "").strip()
    query = (request.GET.get("q") or "").strip()

    qs = AuditLog.objects.select_related("actor")
    if action_filter:
        qs = qs.filter(action=action_filter)
    if query:
        qs = qs.filter(
            Q(summary__icontains=query)
            | Q(action__icontains=query)
            | Q(target_type__icontains=query)
            | Q(target_id__icontains=query)
        )

    paginator = Paginator(qs, 40)
    page_obj = paginator.get_page(request.GET.get("page"))

    distinct_actions = list(
        AuditLog.objects.values_list("action", flat=True).distinct().order_by("action")[:100]
    )

    return render(
        request,
        "core/audit_log.html",
        {
            "page_obj": page_obj,
            "action_filter": action_filter,
            "query": query,
            "distinct_actions": distinct_actions,
        },
    )


@login_required
@require_POST
def flag_content_view(request):
    """Allow TL1+ users to report a recording, forum post, or sample set."""
    if not _user_can_flag(request.user):
        msg = _("Only Trust Level 1+ members can report content.")
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": msg}, status=403)
        messages.error(request, msg)
        return redirect(_safe_back_url(request))

    if not check_rate_limit("flag_content", str(request.user.pk), limit=10, window_seconds=3600):
        msg = _("You have submitted too many reports recently. Please wait before flagging again.")
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": msg}, status=429)
        messages.error(request, msg)
        return redirect(_safe_back_url(request))

    target_type = (request.POST.get("target_type") or "").strip()
    target_id = (request.POST.get("target_id") or "").strip()
    details = (request.POST.get("details") or "").strip()[:1000]

    canonical_target_id = ""
    if target_id:
        try:
            canonical_target_id = str(uuid.UUID(target_id))
        except (ValueError, TypeError):
            canonical_target_id = ""

    if target_type not in ALLOWED_FLAG_TYPES or not canonical_target_id:
        msg = _("Invalid report target.")
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": msg}, status=400)
        messages.error(request, msg)
        return redirect(_safe_back_url(request))

    target_id = canonical_target_id

    existing = ModerationItem.objects.filter(
        target_type=target_type,
        target_id=target_id,
        reported_by=request.user,
        status=ModerationItem.Status.PENDING,
    ).first()

    if existing is None:
        item = ModerationItem.objects.create(
            reason=ModerationItem.Reason.USER_FLAG,
            status=ModerationItem.Status.PENDING,
            target_type=target_type,
            target_id=target_id,
            reported_by=request.user,
            details=details or "Flagged by community member.",
        )
        AuditLog.record(
            actor=request.user,
            action="moderation.user_flag",
            target_type=target_type,
            target_id=target_id,
            summary=f"User flagged {target_type}:{target_id}. {details[:140]}",
            metadata={"moderation_item_id": str(item.id)},
            request=request,
        )
    else:
        item = existing

    if _wants_json(request):
        return JsonResponse({"ok": True, "item_id": str(item.id), "message": _("Report submitted.")})

    messages.success(request, _("Thank you — your report has been queued for moderators."))
    return redirect(_safe_back_url(request))


@require_POST
def set_language_view(request):
    """Switch interface language for the current user (persisted to profile if logged in + cookie)."""
    from django.conf import settings
    from django.utils import translation

    supported = {code for code, _ in getattr(settings, "LANGUAGES", [("en", "English")])}
    lang = (request.POST.get("language") or "").strip()
    if lang not in supported:
        lang = getattr(settings, "LANGUAGE_CODE", "en") or "en"

    if request.user.is_authenticated and hasattr(request.user, "preferred_language"):
        if request.user.preferred_language != lang:
            request.user.preferred_language = lang
            request.user.save(update_fields=["preferred_language"])

    translation.activate(lang)
    response = redirect(_safe_back_url(request))
    response.set_cookie(
        getattr(settings, "LANGUAGE_COOKIE_NAME", "vpo_language"),
        lang,
        max_age=getattr(settings, "LANGUAGE_COOKIE_AGE", 365 * 24 * 60 * 60),
        samesite="Lax",
        secure=getattr(settings, "LANGUAGE_COOKIE_SECURE", not settings.DEBUG),
    )
    return response
