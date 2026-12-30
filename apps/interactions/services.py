"""Service layer for curated reactions, notifications, and direct messages."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.db.models import Count, Q
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from apps.core.antispam import check_rate_limit
from apps.core.models import ModerationItem
from apps.core.spam_classifier import classify_tl0_content
from apps.interactions.models import DirectMessage, Notification, Reaction, ReactionType

logger = logging.getLogger(__name__)

DEFAULT_REACTION_TYPES: tuple[dict[str, Any], ...] = (
    {"code": "plus_one", "label": "+1", "emoji": "👍", "sort_order": 10},
    {"code": "applause", "label": "Applause", "emoji": "👏", "sort_order": 20},
    {"code": "heart", "label": "Heart", "emoji": "❤️", "sort_order": 30},
    {"code": "insightful", "label": "Insightful", "emoji": "💡", "sort_order": 40},
)

TARGET_MODEL_MAP: dict[str, tuple[str, str]] = {
    Reaction.TARGET_RECORDING: ("recordings", "Recording"),
    Reaction.TARGET_SAMPLE_SET: ("catalog", "SampleSet"),
    Reaction.TARGET_FORUM_POST: ("forum", "ForumPost"),
}

MAX_DM_BODY_LENGTH = 20000


def ensure_default_reaction_types() -> list[ReactionType]:
    """Idempotently create the default curated reaction types."""
    created_or_existing: list[ReactionType] = []
    for spec in DEFAULT_REACTION_TYPES:
        obj, _ = ReactionType.objects.get_or_create(
            code=spec["code"],
            defaults={
                "label": spec["label"],
                "emoji": spec["emoji"],
                "sort_order": spec["sort_order"],
                "is_active": True,
            },
        )
        created_or_existing.append(obj)
    return created_or_existing


def _sanitize_notification_url(raw_url: str) -> str:
    """Allow only empty, safe relative '/' paths (not '//'), or http(s) URLs."""
    url = (raw_url or "").strip()[:300]
    if not url:
        return ""
    if any(ord(ch) < 32 for ch in url):
        return ""
    if url.startswith("/") and not url.startswith("//"):
        return url
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return url
    return ""


def notify(
    recipient,
    kind: str,
    title: str,
    message: str = "",
    link_url: str = "",
    actor=None,
) -> Notification | None:
    """Create a notification for ``recipient``, skipping self-notifications and deleted users."""
    if recipient is None or not getattr(recipient, "pk", None):
        return None
    if actor is not None and getattr(actor, "pk", None) == recipient.pk:
        return None
    if getattr(recipient, "deleted_at", None) is not None:
        return None

    valid_kinds = {choice[0] for choice in Notification.KIND_CHOICES}
    safe_kind = kind if kind in valid_kinds else Notification.KIND_SYSTEM
    safe_title = (title or "").strip()[:220]
    if not safe_title:
        return None

    safe_actor = actor if (actor is not None and getattr(actor, "pk", None)) else None
    safe_link_url = _sanitize_notification_url(link_url)

    if safe_kind == Notification.KIND_REACTION and safe_actor is not None:
        dedup_cutoff = timezone.now() - timedelta(minutes=60)
        if Notification.objects.filter(
            recipient=recipient,
            actor=safe_actor,
            kind=Notification.KIND_REACTION,
            link_url=safe_link_url,
            created_at__gte=dedup_cutoff,
        ).exists():
            return None

    return Notification.objects.create(
        recipient=recipient,
        actor=safe_actor,
        kind=safe_kind,
        title=safe_title,
        message=(message or "").strip(),
        link_url=safe_link_url,
    )


def _extract_target_owner(obj):
    """Find the owning/authoring User on a target model instance."""
    for attr in ("uploader", "author", "owner", "user", "submitted_by", "created_by"):
        candidate = getattr(obj, attr, None)
        if candidate is not None and getattr(candidate, "pk", None):
            return candidate
    return None


def _extract_target_url(target_type: str, obj) -> str:
    """Resolve the best-effort canonical URL for a reaction target."""
    if hasattr(obj, "get_absolute_url"):
        try:
            url = obj.get_absolute_url()
            if url:
                return str(url)
        except Exception:
            logger.debug("get_absolute_url failed for %s:%s", target_type, getattr(obj, "pk", ""))

    if target_type == Reaction.TARGET_FORUM_POST:
        thread = getattr(obj, "topic", None) or getattr(obj, "thread", None)
        if thread is not None and hasattr(thread, "get_absolute_url"):
            try:
                thread_url = thread.get_absolute_url()
                if thread_url:
                    return f"{thread_url}#post-{obj.pk}"
            except Exception:
                pass
    elif target_type == Reaction.TARGET_RECORDING and getattr(obj, "slug", None):
        return f"/recordings/{obj.slug}/"
    elif target_type == Reaction.TARGET_SAMPLE_SET and getattr(obj, "slug", None):
        return f"/catalog/sample-sets/{obj.slug}/"
    return ""


def _extract_target_label(target_type: str, obj) -> str:
    """Human-friendly label for notification titles."""
    for attr in ("title", "name"):
        val = getattr(obj, attr, None)
        if isinstance(val, str) and val.strip():
            return f'"{val.strip()[:80]}"'
    if target_type == Reaction.TARGET_FORUM_POST:
        thread = getattr(obj, "topic", None) or getattr(obj, "thread", None)
        thread_title = getattr(thread, "title", None) if thread is not None else None
        if isinstance(thread_title, str) and thread_title.strip():
            return f'your reply in "{thread_title.strip()[:70]}"'
        return "your forum post"
    return f"your {target_type.replace('_', ' ')}"


def resolve_target(target_type: str, target_id: str) -> tuple[Any | None, Any | None, str]:
    """Lazily resolve a reaction target object, its owner User, and its link URL."""
    entry = TARGET_MODEL_MAP.get(target_type)
    if not entry:
        return None, None, ""

    target_id_str = str(target_id or "").strip()
    if not target_id_str:
        return None, None, ""

    try:
        model = apps.get_model(*entry)
    except LookupError:
        return None, None, ""

    try:
        obj = model.objects.filter(pk=target_id_str).first()
    except (ValueError, TypeError, ValidationError):
        return None, None, ""

    if obj is None:
        return None, None, ""

    if getattr(obj, "deleted_at", None) is not None or getattr(obj, "is_deleted", False):
        return None, None, ""

    if target_type == Reaction.TARGET_RECORDING:
        if getattr(obj, "status", None) != "published":
            return None, None, ""
    elif target_type == Reaction.TARGET_SAMPLE_SET:
        if getattr(obj, "is_pending_mod", False):
            return None, None, ""
    elif target_type == Reaction.TARGET_FORUM_POST:
        if getattr(obj, "is_pending_mod", False):
            return None, None, ""
        topic = getattr(obj, "topic", None)
        if topic is not None and getattr(topic, "deleted_at", None) is not None:
            return None, None, ""

    owner = _extract_target_owner(obj)
    link_url = _extract_target_url(target_type, obj)
    return obj, owner, link_url


def toggle_reaction(
    user,
    target_type: str,
    target_id: str,
    reaction_code: str,
) -> dict[str, Any]:
    """Toggle a curated reaction on a target, update denormalized count, and notify owner."""
    if user is None or not getattr(user, "is_authenticated", False):
        return {"ok": False, "error": "Authentication required.", "status": 401}

    if getattr(user, "is_banned", False) or getattr(user, "deleted_at", None) is not None:
        return {"ok": False, "error": "Your account cannot add reactions.", "status": 403}

    target_type_clean = (target_type or "").strip()
    target_id_clean = str(target_id or "").strip()
    reaction_code_clean = (reaction_code or "").strip()

    if target_type_clean not in TARGET_MODEL_MAP:
        return {"ok": False, "error": "Invalid reaction target type.", "status": 400}

    if not target_id_clean:
        return {"ok": False, "error": "Missing target identifier.", "status": 400}

    if not ReactionType.objects.exists():
        ensure_default_reaction_types()

    reaction_type = ReactionType.objects.filter(
        code=reaction_code_clean,
        is_active=True,
    ).first()
    if reaction_type is None:
        return {"ok": False, "error": "Invalid or inactive reaction type.", "status": 400}

    target_obj, owner_user, link_url = resolve_target(target_type_clean, target_id_clean)
    if target_obj is None:
        return {"ok": False, "error": "Target item not found.", "status": 404}

    canonical_target_id = str(target_obj.pk)

    with transaction.atomic():
        existing = Reaction.objects.filter(
            user=user,
            reaction_type=reaction_type,
            target_type=target_type_clean,
            target_id=canonical_target_id,
        ).first()

        if existing is not None:
            existing.delete()
            active = False
        else:
            Reaction.objects.create(
                user=user,
                reaction_type=reaction_type,
                target_type=target_type_clean,
                target_id=canonical_target_id,
            )
            active = True

        count = Reaction.objects.filter(
            reaction_type=reaction_type,
            target_type=target_type_clean,
            target_id=canonical_target_id,
        ).count()

        total_count = Reaction.objects.filter(
            target_type=target_type_clean,
            target_id=canonical_target_id,
        ).count()

        target_field_names = {
            f.name for f in target_obj._meta.get_fields() if hasattr(f, "name")
        }
        if "reaction_count" in target_field_names:
            target_obj.__class__.objects.filter(pk=target_obj.pk).update(
                reaction_count=total_count
            )

    if active and owner_user is not None:
        target_label = _extract_target_label(target_type_clean, target_obj)
        notify(
            recipient=owner_user,
            kind=Notification.KIND_REACTION,
            title=f"{user.username} reacted {reaction_type.emoji} {reaction_type.label} to {target_label}",
            message="",
            link_url=link_url,
            actor=user,
        )

    return {
        "ok": True,
        "active": active,
        "count": count,
        "total_count": total_count,
        "reaction": reaction_type.code,
    }


def get_reaction_items(target_type: str, target_id: str, user=None) -> list[dict[str, Any]]:
    """Return ordered active reaction types with per-target counts and current-user active state."""
    target_id_str = str(target_id or "").strip()
    try:
        reaction_types = list(
            ReactionType.objects.filter(is_active=True).order_by("sort_order", "code")
        )
        if not reaction_types and not ReactionType.objects.exists():
            ensure_default_reaction_types()
            reaction_types = list(
                ReactionType.objects.filter(is_active=True).order_by("sort_order", "code")
            )
    except DatabaseError:
        return []

    if not reaction_types:
        return []

    counts_map: dict[int, int] = {}
    user_active_ids: set[int] = set()

    if target_type and target_id_str:
        try:
            agg = (
                Reaction.objects.filter(target_type=target_type, target_id=target_id_str)
                .values("reaction_type_id")
                .annotate(total=Count("id"))
            )
            counts_map = {row["reaction_type_id"]: row["total"] for row in agg}

            if user is not None and getattr(user, "is_authenticated", False):
                user_active_ids = set(
                    Reaction.objects.filter(
                        target_type=target_type,
                        target_id=target_id_str,
                        user=user,
                    ).values_list("reaction_type_id", flat=True)
                )
        except DatabaseError:
            counts_map = {}
            user_active_ids = set()

    return [
        {
            "code": rt.code,
            "label": rt.label,
            "emoji": rt.emoji,
            "count": counts_map.get(rt.pk, 0),
            "active": rt.pk in user_active_ids,
        }
        for rt in reaction_types
    ]


def check_users_blocked(user_a, user_b) -> tuple[bool, bool]:
    """Return ``(a_blocked_b, b_blocked_a)`` using ``accounts.UserBlock``."""
    if user_a is None or user_b is None:
        return False, False
    try:
        UserBlock = apps.get_model("accounts", "UserBlock")
    except LookupError:
        return False, False

    a_blocked_b = UserBlock.objects.filter(blocker=user_a, blocked=user_b).exists()
    b_blocked_a = UserBlock.objects.filter(blocker=user_b, blocked=user_a).exists()
    return a_blocked_b, b_blocked_a


def send_direct_message(
    sender,
    recipient,
    body_markdown: str,
    subject: str = "",
    request=None,
) -> tuple[DirectMessage | None, str]:
    """Validate permissions, blocks, and rate limits, then create a DirectMessage and notify."""
    if sender is None or not getattr(sender, "is_authenticated", False):
        return None, "You must be signed in to send direct messages."

    if getattr(sender, "is_banned", False) or getattr(sender, "deleted_at", None) is not None:
        return None, "Your account is not permitted to send direct messages."

    if recipient is None or not getattr(recipient, "pk", None):
        return None, "Recipient not found."

    if sender.pk == recipient.pk:
        return None, "You cannot send a direct message to yourself."

    if (
        getattr(recipient, "deleted_at", None) is not None
        or getattr(recipient, "is_banned", False)
        or not getattr(recipient, "is_active", True)
    ):
        return None, "This user cannot receive direct messages."

    body_clean = (body_markdown or "").strip()
    if not body_clean:
        return None, "Message body cannot be empty."
    if len(body_clean) > MAX_DM_BODY_LENGTH:
        return None, f"Message is too long (maximum {MAX_DM_BODY_LENGTH:,} characters)."

    subject_clean = (subject or "").strip()[:200]

    sender_blocked_recipient, recipient_blocked_sender = check_users_blocked(sender, recipient)
    if sender_blocked_recipient:
        return None, "You have blocked this user. Unblock them first to send a direct message."
    if recipient_blocked_sender:
        return None, "You cannot send direct messages to this user."

    # Enforce per-user DM rate limit (stricter for TL0 accounts)
    is_mod = (
        getattr(sender, "is_moderator", False)
        or getattr(sender, "is_staff", False)
        or getattr(sender, "is_superuser", False)
    )
    tl = int(getattr(sender, "trust_level", 0) or 0)
    if not is_mod:
        dm_limit = 10 if tl == 0 else 40
        if not check_rate_limit("interactions:dm", str(sender.pk), limit=dm_limit, window_seconds=3600):
            return (
                None,
                "You have reached the direct message rate limit. Please wait before sending more messages.",
            )

    # Layered AI / heuristic spam triage for TL0 direct messages
    spam_verdict = None
    if not is_mod and tl == 0 and getattr(settings, "SPAM_AI_CHECK_TL0_DMS", True):
        spam_verdict = classify_tl0_content(
            body_clean,
            content_type="dm",
            subject=subject_clean,
            author=sender,
        )

    if spam_verdict is not None and spam_verdict.is_spam:
        with transaction.atomic():
            dm = DirectMessage.objects.create(
                sender=sender,
                recipient=recipient,
                subject=subject_clean,
                body_markdown=body_clean,
                is_pending_mod=True,
                is_read=True,
                spam_score=spam_verdict.score,
                spam_reason=(spam_verdict.reason or "")[:255],
            )
            ModerationItem.objects.create(
                reason=ModerationItem.Reason.AI_SPAM,
                status=ModerationItem.Status.PENDING,
                target_type=ModerationItem.TargetType.DM,
                target_id=str(dm.id),
                reported_by=sender,
                details=(
                    f"[{spam_verdict.layer} score={spam_verdict.score:.2f}] {spam_verdict.reason}\n"
                    f"To: {recipient.username}\n"
                    f"Subject: {subject_clean}\n\n"
                    f"{body_clean[:300]}"
                ),
            )
        return dm, ""

    dm = DirectMessage.objects.create(
        sender=sender,
        recipient=recipient,
        subject=subject_clean,
        body_markdown=body_clean,
    )

    try:
        thread_url = reverse("interactions:dm_thread", kwargs={"username": sender.username})
    except NoReverseMatch:
        thread_url = f"/interactions/messages/with/{sender.username}/"

    preview = body_clean.replace("\r", " ").replace("\n", " ")
    if len(preview) > 160:
        preview = preview[:157].rstrip() + "…"

    notif_title = f"Direct message from {sender.username}"
    if subject_clean:
        notif_title = f"{notif_title}: {subject_clean}"

    notify(
        recipient=recipient,
        kind=Notification.KIND_DM,
        title=notif_title,
        message=preview,
        link_url=thread_url,
        actor=sender,
    )

    return dm, ""


def get_dm_conversations(user) -> list[dict[str, Any]]:
    """Return conversation summaries grouped by partner, ordered by most recent message."""
    visible_qs = (
        DirectMessage.objects.filter(
            Q(sender=user, deleted_by_sender=False)
            | Q(recipient=user, deleted_by_recipient=False, is_pending_mod=False)
        )
        .select_related("sender", "recipient")
        .order_by("-created_at")
    )

    conversations: dict[Any, dict[str, Any]] = {}
    ordered_keys: list[Any] = []

    for msg in visible_qs:
        if msg.sender_id == user.pk:
            partner = msg.recipient
            is_incoming_unread = False
        else:
            partner = msg.sender
            is_incoming_unread = not msg.is_read

        partner_id = partner.pk
        if partner_id not in conversations:
            ordered_keys.append(partner_id)
            conversations[partner_id] = {
                "partner": partner,
                "latest_message": msg,
                "unread_count": 1 if is_incoming_unread else 0,
                "message_count": 1,
            }
        else:
            entry = conversations[partner_id]
            entry["message_count"] += 1
            if is_incoming_unread:
                entry["unread_count"] += 1

    return [conversations[pid] for pid in ordered_keys]
