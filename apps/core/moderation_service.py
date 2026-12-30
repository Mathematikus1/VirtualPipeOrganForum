"""Reversible moderation and safe spam-nuke service (zero circular imports)."""
from __future__ import annotations

import uuid
from datetime import timedelta

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import DatabaseError, models, transaction
from django.utils import timezone

from apps.core.models import AuditLog, ModerationItem, SiteConfig


def _get_model_safe(app_label: str, model_name: str):
    try:
        return apps.get_model(app_label, model_name)
    except LookupError:
        return None


def _model_field_names(model) -> set[str]:
    return {f.name for f in model._meta.get_fields() if hasattr(f, "name")}


def _find_owner_field(model, candidates=("uploader", "author", "owner", "user", "created_by", "uploaded_by")):
    field_names = _model_field_names(model)
    for name in candidates:
        if name in field_names:
            return name
    return None


def _all_objects(model):
    """Return unfiltered manager when a model overrides default objects with soft-delete filter."""
    if hasattr(model, "all_objects"):
        return model.all_objects
    if hasattr(model, "_base_manager"):
        return model._base_manager
    return model.objects


def _collect_user_media_asset_ids(target_user, recordings_qs) -> set:
    """Gather MediaAsset PKs belonging to target_user directly or via recordings."""
    asset_ids: set = set()
    MediaAsset = _get_model_safe("media_pipeline", "MediaAsset")
    if MediaAsset is None:
        return asset_ids

    owner_field = _find_owner_field(MediaAsset, ("owner", "uploaded_by", "user", "uploader"))
    if owner_field:
        asset_ids.update(
            _all_objects(MediaAsset)
            .filter(**{owner_field: target_user})
            .values_list("pk", flat=True)
        )

    if recordings_qs is not None:
        Recording = recordings_qs.model
        for field in Recording._meta.concrete_fields:
            if isinstance(field, models.ForeignKey) and field.related_model == MediaAsset:
                ids = recordings_qs.exclude(**{f"{field.name}__isnull": True}).values_list(
                    f"{field.name}_id", flat=True
                )
                asset_ids.update(ids)
        # Check reverse FK from MediaAsset -> Recording
        for field in MediaAsset._meta.concrete_fields:
            if isinstance(field, models.ForeignKey) and field.related_model == Recording:
                ids = _all_objects(MediaAsset).filter(
                    **{f"{field.name}__in": recordings_qs}
                ).values_list("pk", flat=True)
                asset_ids.update(ids)

    return asset_ids


def _soft_delete_owned(model, target_user, now) -> tuple[int, models.QuerySet | None]:
    if model is None:
        return 0, None
    owner_field = _find_owner_field(model)
    if not owner_field:
        return 0, None
    field_names = _model_field_names(model)
    qs = _all_objects(model).filter(**{owner_field: target_user})
    if "deleted_at" in field_names:
        to_update = qs.filter(deleted_at__isnull=True)
        updates = {"deleted_at": now}
        if "is_deleted" in field_names:
            updates["is_deleted"] = True
        if model._meta.label_lower == "recordings.recording" and "status" in field_names:
            updates["status"] = "deleted"
        count = to_update.update(**updates)
        return count, qs
    if "is_deleted" in field_names:
        count = qs.filter(is_deleted=False).update(is_deleted=True)
        return count, qs
    return 0, qs


def _restore_owned(model, target_user, nuke_cutoff=None, pre_nuke_statuses: dict[str, str] | None = None) -> int:
    if model is None:
        return 0
    owner_field = _find_owner_field(model)
    if not owner_field:
        return 0
    field_names = _model_field_names(model)
    qs = _all_objects(model).filter(**{owner_field: target_user})
    if "deleted_at" in field_names:
        deleted_qs = qs.filter(deleted_at__isnull=False)
        if nuke_cutoff is not None:
            deleted_qs = deleted_qs.filter(deleted_at__gte=nuke_cutoff)
        if model._meta.label_lower == "recordings.recording" and "status" in field_names:
            status_map = pre_nuke_statuses or {}
            restored = 0
            for rec in list(deleted_qs):
                rec.deleted_at = None
                u_fields = ["deleted_at"]
                if "is_deleted" in field_names:
                    rec.is_deleted = False
                    u_fields.append("is_deleted")
                if getattr(rec, "status", "") == "deleted":
                    prev_status = status_map.get(str(rec.pk), "published")
                    if not prev_status or prev_status == "deleted":
                        prev_status = "published"
                    rec.status = prev_status
                    u_fields.append("status")
                rec.save(update_fields=u_fields)
                restored += 1
            return restored
        updates = {"deleted_at": None}
        if "is_deleted" in field_names:
            updates["is_deleted"] = False
        return deleted_qs.update(**updates)
    if "is_deleted" in field_names:
        return qs.filter(is_deleted=True).update(is_deleted=False)
    return 0


@transaction.atomic
def safe_spam_nuke(actor, target_user, reason: str, request=None) -> dict:
    """Ban a spammer, soft-delete all owned content, and schedule delayed media purge.

    Physical files are NEVER immediately deleted; MediaAsset rows receive a ``purge_after``
    timestamp based on ``SiteConfig.soft_delete_retention_days`` so mistakes are reversible.
    """
    now = timezone.now()
    config = SiteConfig.get_solo()
    purge_after = now + timedelta(days=config.soft_delete_retention_days)

    user_fields = _model_field_names(target_user.__class__)
    user_update_fields: list[str] = []

    if "is_banned" in user_fields:
        target_user.is_banned = True
        user_update_fields.append("is_banned")
    if "is_active" in user_fields:
        target_user.is_active = False
        user_update_fields.append("is_active")
    if "deleted_at" in user_fields:
        target_user.deleted_at = now
        user_update_fields.append("deleted_at")
    if "ban_reason" in user_fields and reason:
        target_user.ban_reason = reason
        user_update_fields.append("ban_reason")

    if user_update_fields:
        target_user.save(update_fields=user_update_fields)
    else:
        target_user.save()

    Recording = _get_model_safe("recordings", "Recording")
    ForumPost = _get_model_safe("forum", "ForumPost")
    ForumTopic = _get_model_safe("forum", "ForumTopic") or _get_model_safe("forum", "ForumThread")
    Playlist = _get_model_safe("recordings", "Playlist") or _get_model_safe("interactions", "Playlist")
    MediaAsset = _get_model_safe("media_pipeline", "MediaAsset")

    pre_nuke_recording_statuses: dict[str, str] = {}
    if Recording is not None:
        rec_owner = _find_owner_field(Recording)
        rec_fields = _model_field_names(Recording)
        if rec_owner and "status" in rec_fields and "deleted_at" in rec_fields:
            pre_nuke_recording_statuses = {
                str(pk): st
                for pk, st in _all_objects(Recording)
                .filter(**{rec_owner: target_user, "deleted_at__isnull": True})
                .values_list("pk", "status")
            }

    recordings_count, recordings_qs = _soft_delete_owned(Recording, target_user, now)
    posts_count, _ = _soft_delete_owned(ForumPost, target_user, now)
    threads_count, _ = _soft_delete_owned(ForumTopic, target_user, now)
    playlists_count, _ = _soft_delete_owned(Playlist, target_user, now)

    media_assets_count = 0
    if MediaAsset is not None:
        asset_ids = _collect_user_media_asset_ids(target_user, recordings_qs)
        if asset_ids:
            ma_fields = _model_field_names(MediaAsset)
            if "purge_after" in ma_fields:
                asset_qs = _all_objects(MediaAsset).filter(pk__in=asset_ids)
                if "deleted_at" in ma_fields:
                    asset_qs = asset_qs.filter(deleted_at__isnull=True)
                media_assets_count = asset_qs.update(purge_after=purge_after)

    counts = {
        "user_id": str(target_user.pk),
        "username": getattr(target_user, "username", str(target_user)),
        "recordings_soft_deleted": recordings_count,
        "forum_posts_soft_deleted": posts_count,
        "forum_threads_soft_deleted": threads_count,
        "playlists_soft_deleted": playlists_count,
        "media_assets_scheduled_for_purge": media_assets_count,
        "purge_after": purge_after.isoformat(),
        "retention_days": config.soft_delete_retention_days,
        "reason": reason,
        "pre_nuke_recording_statuses": pre_nuke_recording_statuses,
    }

    AuditLog.record(
        actor=actor,
        action="user.safe_spam_nuke",
        target_type="user",
        target_id=str(target_user.pk),
        summary=(
            f"Safe spam nuke on '{counts['username']}': soft-deleted "
            f"{recordings_count} recordings, {posts_count} forum posts, "
            f"{threads_count} threads, {playlists_count} playlists; scheduled "
            f"{media_assets_count} media assets for purge after "
            f"{config.soft_delete_retention_days}d. Reason: {reason or 'n/a'}"
        ),
        metadata=counts,
        request=request,
    )
    return counts


@transaction.atomic
def restore_user_from_nuke(actor, target_user, request=None) -> dict:
    """Reverse a safe spam nuke within the soft-delete retention window."""
    user_fields = _model_field_names(target_user.__class__)
    original_deleted_at = getattr(target_user, "deleted_at", None)
    nuke_cutoff = (
        original_deleted_at - timedelta(seconds=5) if original_deleted_at is not None else None
    )

    user_update_fields: list[str] = []
    if "is_banned" in user_fields:
        target_user.is_banned = False
        user_update_fields.append("is_banned")
    if "is_active" in user_fields:
        target_user.is_active = True
        user_update_fields.append("is_active")
    if "deleted_at" in user_fields:
        target_user.deleted_at = None
        user_update_fields.append("deleted_at")
    if "ban_reason" in user_fields:
        target_user.ban_reason = ""
        user_update_fields.append("ban_reason")

    if user_update_fields:
        target_user.save(update_fields=user_update_fields)
    else:
        target_user.save()

    Recording = _get_model_safe("recordings", "Recording")
    ForumPost = _get_model_safe("forum", "ForumPost")
    ForumTopic = _get_model_safe("forum", "ForumTopic") or _get_model_safe("forum", "ForumThread")
    Playlist = _get_model_safe("recordings", "Playlist") or _get_model_safe("interactions", "Playlist")
    MediaAsset = _get_model_safe("media_pipeline", "MediaAsset")

    last_nuke_log = (
        AuditLog.objects.filter(
            action="user.safe_spam_nuke",
            target_id=str(target_user.pk),
        )
        .order_by("-created_at")
        .first()
    )
    pre_nuke_statuses = None
    if last_nuke_log and isinstance(last_nuke_log.metadata, dict):
        saved = last_nuke_log.metadata.get("pre_nuke_recording_statuses")
        if isinstance(saved, dict):
            pre_nuke_statuses = saved

    recordings_restored = _restore_owned(
        Recording,
        target_user,
        nuke_cutoff=nuke_cutoff,
        pre_nuke_statuses=pre_nuke_statuses,
    )
    posts_restored = _restore_owned(ForumPost, target_user, nuke_cutoff=nuke_cutoff)
    threads_restored = _restore_owned(ForumTopic, target_user, nuke_cutoff=nuke_cutoff)
    playlists_restored = _restore_owned(Playlist, target_user, nuke_cutoff=nuke_cutoff)

    media_assets_restored = 0
    if MediaAsset is not None:
        recordings_qs = None
        if Recording is not None:
            rec_owner = _find_owner_field(Recording)
            if rec_owner:
                recordings_qs = _all_objects(Recording).filter(**{rec_owner: target_user})
        asset_ids = _collect_user_media_asset_ids(target_user, recordings_qs)
        if asset_ids:
            ma_fields = _model_field_names(MediaAsset)
            if "purge_after" in ma_fields:
                asset_qs = _all_objects(MediaAsset).filter(
                    pk__in=asset_ids, purge_after__isnull=False
                )
                if "deleted_at" in ma_fields:
                    asset_qs = asset_qs.filter(deleted_at__isnull=True)
                media_assets_restored = asset_qs.update(purge_after=None)

    counts = {
        "user_id": str(target_user.pk),
        "username": getattr(target_user, "username", str(target_user)),
        "recordings_restored": recordings_restored,
        "forum_posts_restored": posts_restored,
        "forum_threads_restored": threads_restored,
        "playlists_restored": playlists_restored,
        "media_assets_restored": media_assets_restored,
    }

    AuditLog.record(
        actor=actor,
        action="user.restore_from_nuke",
        target_type="user",
        target_id=str(target_user.pk),
        summary=(
            f"Restored '{counts['username']}' from spam nuke: restored "
            f"{recordings_restored} recordings, {posts_restored} forum posts, "
            f"{threads_restored} threads, {playlists_restored} playlists, and "
            f"cleared purge schedule on {media_assets_restored} media assets."
        ),
        metadata=counts,
        request=request,
    )
    return counts


def resolve_target_object(target_type: str, target_id: str):
    """Safely look up the model instance referenced by a ModerationItem."""
    mapping = {
        ModerationItem.TargetType.RECORDING: ("recordings", "Recording"),
        ModerationItem.TargetType.FORUM_POST: ("forum", "ForumPost"),
        ModerationItem.TargetType.SAMPLE_SET: ("catalog", "SampleSet"),
        ModerationItem.TargetType.USER: ("accounts", "User"),
        ModerationItem.TargetType.DM: ("interactions", "DirectMessage"),
    }
    entry = mapping.get(target_type)
    if not entry or not target_id:
        return None
    model = _get_model_safe(*entry)
    if model is None:
        return None
    try:
        parsed_id = uuid.UUID(str(target_id).strip())
    except (ValueError, TypeError, AttributeError):
        return None
    try:
        return _all_objects(model).filter(pk=parsed_id).first()
    except (ValueError, TypeError, ValidationError, DatabaseError):
        return None


def resolve_target_owner(target_type: str, target_obj):
    """Return the User who owns or authored a moderation target object."""
    if target_obj is None:
        return None
    if target_type == ModerationItem.TargetType.USER:
        return target_obj
    for attr in ("uploader", "author", "owner", "user", "sender", "created_by", "submitted_by"):
        val = getattr(target_obj, attr, None)
        if val is not None:
            return val
    return None


def _maybe_promote_tl0_user(user) -> bool:
    """Promote a TL0 user to TL1 once they meet SiteConfig.tl1_min_approved_items."""
    if user is None:
        return False
    user_fields = _model_field_names(user.__class__)
    if "trust_level" not in user_fields or getattr(user, "trust_level", 0) != 0:
        return False

    config = SiteConfig.get_solo()
    threshold = max(1, int(config.tl1_min_approved_items))

    if "approved_items_count" in user_fields:
        new_count = int(getattr(user, "approved_items_count", 0) or 0) + 1
        user.approved_items_count = new_count
        update_fields = ["approved_items_count"]
        if new_count >= threshold:
            user.trust_level = 1
            update_fields.append("trust_level")
            user.save(update_fields=update_fields)
            return True
        user.save(update_fields=update_fields)
        return False

    # Fallback: count approved moderation items for this user or promote directly when threshold <= 1
    if threshold <= 1:
        user.trust_level = 1
        user.save(update_fields=["trust_level"])
        return True
    return False


@transaction.atomic
def resolve_moderation_item(
    actor,
    item: ModerationItem,
    approve: bool,
    note: str = "",
    request=None,
) -> ModerationItem:
    """Resolve a pending ModerationItem as approved or rejected and apply side effects."""
    now = timezone.now()
    item.status = ModerationItem.Status.APPROVED if approve else ModerationItem.Status.REJECTED
    item.resolved_by = actor
    item.resolution_note = note or ""
    item.resolved_at = now
    item.save(update_fields=["status", "resolved_by", "resolution_note", "resolved_at"])

    target = resolve_target_object(item.target_type, item.target_id)
    promoted_user = False

    if target is not None:
        fields = _model_field_names(target.__class__)
        update_fields: list[str] = []
        was_pending = bool(getattr(target, "is_pending_mod", False))

        if item.target_type == ModerationItem.TargetType.USER:
            if approve:
                if "is_active" in fields:
                    target.is_active = True
                    update_fields.append("is_active")
                if "is_approved" in fields:
                    target.is_approved = True
                    update_fields.append("is_approved")
                if "is_banned" in fields:
                    target.is_banned = False
                    update_fields.append("is_banned")
            else:
                if "is_active" in fields:
                    target.is_active = False
                    update_fields.append("is_active")
                if "is_banned" in fields:
                    target.is_banned = True
                    update_fields.append("is_banned")
        elif item.target_type == ModerationItem.TargetType.DM:
            if approve:
                if "is_pending_mod" in fields:
                    target.is_pending_mod = False
                    update_fields.append("is_pending_mod")
                if "is_read" in fields:
                    target.is_read = False
                    update_fields.append("is_read")
                if "deleted_by_recipient" in fields and getattr(target, "deleted_by_recipient", False):
                    target.deleted_by_recipient = False
                    update_fields.append("deleted_by_recipient")
            else:
                if "is_pending_mod" in fields:
                    target.is_pending_mod = True
                    update_fields.append("is_pending_mod")
                if "deleted_by_recipient" in fields:
                    target.deleted_by_recipient = True
                    update_fields.append("deleted_by_recipient")
        else:
            if approve:
                if "is_approved" in fields:
                    target.is_approved = True
                    update_fields.append("is_approved")
                if "moderation_status" in fields:
                    target.moderation_status = "approved"
                    update_fields.append("moderation_status")
                if "is_hidden" in fields:
                    target.is_hidden = False
                    update_fields.append("is_hidden")
                if "is_held_for_moderation" in fields:
                    target.is_held_for_moderation = False
                    update_fields.append("is_held_for_moderation")
                if "is_pending_mod" in fields:
                    target.is_pending_mod = False
                    update_fields.append("is_pending_mod")
                if (
                    item.target_type == ModerationItem.TargetType.RECORDING
                    and "status" in fields
                    and getattr(target, "status", "") == "pending_mod"
                ):
                    target.status = "published"
                    update_fields.append("status")
                if "deleted_at" in fields and item.reason in (
                    ModerationItem.Reason.TL0_HOLD,
                    ModerationItem.Reason.AI_SPAM,
                ):
                    target.deleted_at = None
                    update_fields.append("deleted_at")
            else:
                if "is_approved" in fields:
                    target.is_approved = False
                    update_fields.append("is_approved")
                if "moderation_status" in fields:
                    target.moderation_status = "rejected"
                    update_fields.append("moderation_status")
                if "is_hidden" in fields:
                    target.is_hidden = True
                    update_fields.append("is_hidden")
                if "deleted_at" in fields:
                    target.deleted_at = now
                    update_fields.append("deleted_at")

        if update_fields:
            target.save(update_fields=update_fields)

        if approve and item.target_type == ModerationItem.TargetType.DM:
            try:
                from django.urls import NoReverseMatch, reverse

                from apps.interactions.models import Notification
                from apps.interactions.services import notify

                sender = getattr(target, "sender", None)
                recipient = getattr(target, "recipient", None)
                if sender is not None and recipient is not None:
                    try:
                        thread_url = reverse(
                            "interactions:dm_thread",
                            kwargs={"username": sender.username},
                        )
                    except NoReverseMatch:
                        thread_url = f"/interactions/messages/with/{sender.username}/"
                    preview = (
                        (getattr(target, "body_markdown", "") or "")
                        .replace("\r", " ")
                        .replace("\n", " ")
                        .strip()
                    )
                    if len(preview) > 160:
                        preview = preview[:157].rstrip() + "…"
                    subject_clean = (getattr(target, "subject", "") or "").strip()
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
            except Exception:  # noqa: BLE001
                pass

        if (
            approve
            and was_pending
            and item.target_type == ModerationItem.TargetType.FORUM_POST
        ):
            try:
                ForumTopic = _get_model_safe("forum", "ForumTopic")
                topic = getattr(target, "topic", None)
                if ForumTopic is not None and topic is not None:
                    ForumTopic.objects.filter(pk=topic.pk).update(
                        post_count=models.F("post_count") + 1,
                        last_post_at=getattr(target, "created_at", None) or now,
                    )
                    recording_id = getattr(topic, "recording_id", None)
                    if recording_id:
                        from apps.forum.services import _update_recording_comment_count

                        _update_recording_comment_count(recording_id, +1)
            except Exception:  # noqa: BLE001
                pass

        if (
            approve
            and item.target_type == ModerationItem.TargetType.RECORDING
            and "status" in update_fields
            and getattr(target, "status", "") == "published"
        ):
            try:
                from apps.recordings.services import on_recording_published

                on_recording_published(target)
            except Exception:  # noqa: BLE001
                pass

        if (
            approve
            and item.reason in (ModerationItem.Reason.TL0_HOLD, ModerationItem.Reason.AI_SPAM)
            and item.target_type != ModerationItem.TargetType.USER
        ):
            owner = resolve_target_owner(item.target_type, target)
            promoted_user = _maybe_promote_tl0_user(owner)

    action_name = "moderation.approved" if approve else "moderation.rejected"
    AuditLog.record(
        actor=actor,
        action=action_name,
        target_type=item.target_type,
        target_id=item.target_id,
        summary=(
            f"Moderation item {item.id} ({item.target_type}:{item.target_id}, "
            f"reason={item.reason}) marked {item.status}."
            + (f" Note: {note}" if note else "")
        ),
        metadata={
            "moderation_item_id": str(item.id),
            "reason": item.reason,
            "status": item.status,
            "note": note,
            "tl0_promoted_to_tl1": promoted_user,
        },
        request=request,
    )
    return item
