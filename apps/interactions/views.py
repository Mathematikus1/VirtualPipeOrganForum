"""Views for curated reactions, notifications, and direct messages."""
from __future__ import annotations

import json
import urllib.parse
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _, ngettext
from django.views.decorators.http import require_POST

from apps.core.antispam import check_rate_limit
from apps.interactions.models import DirectMessage, Notification
from apps.interactions.services import (
    check_users_blocked,
    get_dm_conversations,
    send_direct_message,
    toggle_reaction,
)


def _is_ajax_or_json(request: HttpRequest) -> bool:
    """Detect AJAX/fetch JSON calls vs. standard HTML form posts."""
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        return True
    accept = (request.headers.get("Accept") or "").lower()
    if "application/json" in accept and "text/html" not in accept:
        return True
    return False


def _safe_back_url(request: HttpRequest, fallback: str = "/") -> str:
    """Resolve a safe local redirect target from POST ``next`` or HTTP_REFERER."""
    for candidate in (
        request.POST.get("next"),
        request.GET.get("next"),
        request.META.get("HTTP_REFERER"),
    ):
        if candidate and url_has_allowed_host_and_scheme(
            url=candidate,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return candidate
    return fallback


@require_POST
def toggle_reaction_view(request: HttpRequest) -> HttpResponse:
    """Toggle a curated reaction via JSON (AJAX) or form-encoded POST (non-JS fallback)."""
    is_json = _is_ajax_or_json(request)

    if not request.user.is_authenticated:
        if is_json:
            return JsonResponse(
                {"ok": False, "error": _("Please sign in to react.")},
                status=401,
            )
        next_url = _safe_back_url(request, fallback="/")
        login_url = reverse(getattr(settings, "LOGIN_URL", "accounts:login"))
        return redirect(f"{login_url}?next={urllib.parse.quote(next_url, safe='/')}")

    if not check_rate_limit("interactions:react", str(request.user.pk), limit=40, window_seconds=60):
        if is_json:
            return JsonResponse(
                {"ok": False, "error": _("Too many reactions in a short time. Please slow down.")},
                status=429,
            )
        messages.warning(request, _("You are reacting too quickly. Please wait a moment."))
        return redirect(_safe_back_url(request, fallback="/"))

    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        try:
            raw = request.body.decode("utf-8") if request.body else "{}"
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": _("Invalid JSON payload.")}, status=400)
        if not isinstance(payload, dict):
            return JsonResponse({"ok": False, "error": _("Invalid JSON payload.")}, status=400)
        target_type = str(payload.get("target_type") or "").strip()
        target_id = str(payload.get("target_id") or "").strip()
        reaction_code = str(payload.get("reaction") or payload.get("reaction_type") or "").strip()
    else:
        target_type = (request.POST.get("target_type") or "").strip()
        target_id = (request.POST.get("target_id") or "").strip()
        reaction_code = (
            request.POST.get("reaction") or request.POST.get("reaction_type") or ""
        ).strip()

    result = toggle_reaction(
        user=request.user,
        target_type=target_type,
        target_id=target_id,
        reaction_code=reaction_code,
    )

    if is_json:
        status_code = 200 if result.get("ok") else int(result.get("status", 400))
        response_data = {k: v for k, v in result.items() if k != "status"}
        return JsonResponse(response_data, status=status_code)

    if not result.get("ok"):
        messages.error(request, result.get("error") or _("Could not update reaction."))
    return redirect(_safe_back_url(request, fallback="/"))


@login_required
def notification_list(request: HttpRequest) -> HttpResponse:
    """List notifications for the signed-in user with unread highlighting and filtering."""
    filter_mode = (request.GET.get("filter") or "all").strip().lower()
    if filter_mode not in ("all", "unread"):
        filter_mode = "all"

    base_qs = Notification.objects.filter(recipient=request.user).select_related("actor")
    unread_count = base_qs.filter(is_read=False).count()
    total_count = base_qs.count()

    qs = base_qs.filter(is_read=False) if filter_mode == "unread" else base_qs
    paginator = Paginator(qs, 30)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "interactions/notifications.html",
        {
            "page_obj": page_obj,
            "notifications": page_obj.object_list,
            "filter_mode": filter_mode,
            "unread_count": unread_count,
            "total_count": total_count,
        },
    )


@login_required
@require_POST
def notifications_mark_read(request: HttpRequest) -> HttpResponse:
    """Mark one notification (by ``notification_id``) or all unread notifications as read."""
    notification_id = (request.POST.get("notification_id") or "").strip()
    updated = 0

    if notification_id:
        try:
            parsed_id = uuid.UUID(notification_id)
        except ValueError:
            parsed_id = None
        if parsed_id is not None:
            updated = Notification.objects.filter(
                pk=parsed_id,
                recipient=request.user,
                is_read=False,
            ).update(is_read=True)
    else:
        updated = Notification.objects.filter(
            recipient=request.user,
            is_read=False,
        ).update(is_read=True)

    if _is_ajax_or_json(request):
        return JsonResponse({"ok": True, "updated": updated})

    if not notification_id and updated > 0:
        messages.success(
            request,
            ngettext(
                "Marked %(count)d notification as read.",
                "Marked %(count)d notifications as read.",
                updated,
            )
            % {"count": updated},
        )
    return redirect(_safe_back_url(request, fallback=reverse("interactions:notification_list")))


@login_required
def dm_inbox(request: HttpRequest) -> HttpResponse:
    """Show direct message conversations grouped by partner with latest preview and unread badge."""
    to_username = (request.GET.get("to") or "").strip()
    if to_username:
        compose_url = reverse("interactions:dm_compose")
        return redirect(f"{compose_url}?to={urllib.parse.quote(to_username)}")

    conversations = get_dm_conversations(request.user)
    total_unread = sum(c["unread_count"] for c in conversations)

    return render(
        request,
        "interactions/dm_inbox.html",
        {
            "conversations": conversations,
            "total_unread": total_unread,
        },
    )


@login_required
def dm_compose(request: HttpRequest) -> HttpResponse:
    """Compose a new direct message, optionally pre-filled via ``?to=<username>``."""
    recipient_username = (request.GET.get("to") or "").strip()
    subject = (request.GET.get("subject") or "").strip()
    body_markdown = ""
    form_error = ""

    if request.method == "POST":
        recipient_username = (request.POST.get("recipient") or "").strip()
        subject = (request.POST.get("subject") or "").strip()
        body_markdown = request.POST.get("body_markdown") or ""

        if not recipient_username:
            form_error = _("Please enter a recipient username.")
        else:
            User = get_user_model()
            recipient = User.objects.filter(username__iexact=recipient_username).first()
            if recipient is None:
                form_error = _('No musician found with username "%(username)s".') % {"username": recipient_username}
            else:
                dm, err = send_direct_message(
                    sender=request.user,
                    recipient=recipient,
                    body_markdown=body_markdown,
                    subject=subject,
                    request=request,
                )
                if dm is not None:
                    if dm.is_pending_mod:
                        messages.info(
                            request,
                            _("Your message has been held for moderator review before delivery."),
                        )
                    else:
                        messages.success(
                            request,
                            _("Message sent to %(username)s.") % {"username": recipient.username},
                        )
                    return redirect("interactions:dm_thread", username=recipient.username)
                form_error = err

    return render(
        request,
        "interactions/dm_compose.html",
        {
            "recipient_username": recipient_username,
            "subject": subject,
            "body_markdown": body_markdown,
            "form_error": form_error,
        },
    )


@login_required
def dm_thread(request: HttpRequest, username: str) -> HttpResponse:
    """Display full conversation history with a user, auto-mark incoming as read, and allow replies."""
    User = get_user_model()
    partner = get_object_or_404(User, username__iexact=username)

    if partner.pk == request.user.pk:
        messages.info(request, _("You cannot open a direct message thread with yourself."))
        return redirect("interactions:dm_inbox")

    form_error = ""
    draft_subject = ""
    draft_body = ""

    if request.method == "POST":
        draft_subject = (request.POST.get("subject") or "").strip()
        draft_body = request.POST.get("body_markdown") or ""
        dm, err = send_direct_message(
            sender=request.user,
            recipient=partner,
            body_markdown=draft_body,
            subject=draft_subject,
            request=request,
        )
        if dm is not None:
            if dm.is_pending_mod:
                messages.info(
                    request,
                    _("Your message has been held for moderator review before delivery."),
                )
            else:
                messages.success(
                    request,
                    _("Reply sent to %(username)s.") % {"username": partner.username},
                )
            return redirect("interactions:dm_thread", username=partner.username)
        form_error = err

    # Auto-mark incoming unread messages from this partner as read
    DirectMessage.objects.filter(
        sender=partner,
        recipient=request.user,
        is_read=False,
        deleted_by_recipient=False,
        is_pending_mod=False,
    ).update(is_read=True)

    thread_messages = list(
        DirectMessage.objects.filter(
            Q(sender=request.user, recipient=partner, deleted_by_sender=False)
            | Q(
                sender=partner,
                recipient=request.user,
                deleted_by_recipient=False,
                is_pending_mod=False,
            )
        )
        .select_related("sender", "recipient")
        .order_by("created_at")
    )

    user_blocked_partner, partner_blocked_user = check_users_blocked(request.user, partner)
    partner_unavailable = (
        getattr(partner, "deleted_at", None) is not None
        or getattr(partner, "is_banned", False)
        or not getattr(partner, "is_active", True)
    )

    block_notice = ""
    if partner_unavailable:
        block_notice = _("This account is no longer available to receive direct messages.")
    elif user_blocked_partner:
        block_notice = _("You have blocked this user. Unblock them on their profile to resume messaging.")
    elif partner_blocked_user:
        block_notice = _("You cannot send new direct messages to this user.")

    can_reply = not block_notice

    return render(
        request,
        "interactions/dm_thread.html",
        {
            "partner": partner,
            "thread_messages": thread_messages,
            "can_reply": can_reply,
            "block_notice": block_notice,
            "form_error": form_error,
            "draft_subject": draft_subject,
            "draft_body": draft_body,
        },
    )
