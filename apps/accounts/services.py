"""Domain services for accounts: GDPR deletion, trust-level promotion, and cross-app helpers."""
from __future__ import annotations

import inspect
import logging
import uuid
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import OperationalError, ProgrammingError, models, transaction
from django.utils import timezone

from apps.accounts.models import User, UserBlock

logger = logging.getLogger(__name__)


def _get_model(app_label: str, model_name: str):
    """Lazily resolve a model class without hard cross-app imports."""
    try:
        return apps.get_model(app_label, model_name)
    except LookupError:
        return None


def _field_names(model) -> set[str]:
    return {f.name for f in model._meta.get_fields()}


def _find_user_fk_field(model, preferred: tuple[str, ...] = ("uploader", "author", "user", "owner", "recipient", "created_by")) -> str | None:
    """Locate the ForeignKey field pointing to accounts.User on a given model."""
    fields_by_name = {f.name: f for f in model._meta.get_fields()}
    for name in preferred:
        field = fields_by_name.get(name)
        if field is not None and isinstance(field, models.ForeignKey):
            related = getattr(field, "related_model", None)
            if related is User or (related is not None and related._meta.label_lower == "accounts.user"):
                return name
    for field in model._meta.get_fields():
        if isinstance(field, models.ForeignKey):
            related = getattr(field, "related_model", None)
            if related is User or (related is not None and related._meta.label_lower == "accounts.user"):
                return field.name
    return None


def record_audit_log(
    *,
    action: str,
    summary: str = "",
    actor: User | None = None,
    target: Any = None,
    target_type: str = "",
    target_id: str = "",
    details: dict[str, Any] | None = None,
    request=None,
) -> None:
    """Safely invoke apps.core.models.AuditLog.record matching its signature."""
    AuditLog = _get_model("core", "AuditLog")
    if AuditLog is None or not hasattr(AuditLog, "record"):
        return

    payload = details or {}
    resolved_summary = summary or f"{action} ({target_type}:{target_id})"
    try:
        sig = inspect.signature(AuditLog.record)
        params = sig.parameters
        accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

        kwargs: dict[str, Any] = {}
        if "actor" in params or accepts_varkw:
            kwargs["actor"] = actor
        if "action" in params or accepts_varkw:
            kwargs["action"] = action
        if "summary" in params or accepts_varkw:
            kwargs["summary"] = resolved_summary

        if "target" in params and target is not None:
            kwargs["target"] = target
        if "target_type" in params:
            kwargs["target_type"] = target_type
        if "target_id" in params:
            kwargs["target_id"] = target_id
        if "object_type" in params and "target_type" not in params:
            kwargs["object_type"] = target_type
        if "object_id" in params and "target_id" not in params:
            kwargs["object_id"] = target_id

        for detail_key in ("metadata", "details", "extra", "data", "payload"):
            if detail_key in params:
                kwargs[detail_key] = payload
                break

        if "request" in params:
            kwargs["request"] = request
        elif "ip_address" in params and request is not None:
            try:
                from apps.core.antispam import get_client_ip

                kwargs["ip_address"] = get_client_ip(request)
            except Exception:
                kwargs["ip_address"] = ""

        AuditLog.record(**kwargs)
    except Exception:
        logger.exception("Failed to record AuditLog entry for action=%s", action)


def get_owned_sample_sets(user: User) -> list[Any]:
    """Return the SampleSet instances owned by a user, tolerating M2M or JSON ID storage."""
    if hasattr(user, "owned_sample_sets"):
        try:
            rel = getattr(user, "owned_sample_sets")
            if hasattr(rel, "all"):
                return list(rel.all())
        except (OperationalError, ProgrammingError):
            return []

    SampleSet = _get_model("catalog", "SampleSet")
    raw_ids = getattr(user, "owned_sample_set_ids", None)
    if SampleSet is None or not isinstance(raw_ids, list):
        return []
    valid_ids: list[str] = []
    for item in raw_ids:
        if item is None or isinstance(item, (bool, dict, list)):
            continue
        try:
            valid_ids.append(str(uuid.UUID(str(item))))
        except (ValueError, TypeError, AttributeError):
            continue
    if not valid_ids:
        return []
    try:
        order_field = "name" if "name" in _field_names(SampleSet) else "pk"
        return list(SampleSet.objects.filter(pk__in=valid_ids).order_by(order_field))
    except (OperationalError, ProgrammingError, ValueError, TypeError, ValidationError):
        return []


def delete_account_gdpr(user: User, actor: User | None = None, request=None) -> dict[str, Any]:
    """
    Irreversible GDPR account erasure:
      1. Scrubs PII on User, removes avatar file, disables login, sets unusable password.
      2. Marks all recordings.Recording as deleted and schedules immediate purge_after=now()
         on all media_pipeline.MediaAsset rows + enqueues a purge_assets TranscodeJob
         (purging both hot storage and cold archive).
      3. Anonymizes all forum.ForumPost rows authored by the user while preserving thread body.
      4. Deletes the user's Playlists, Notifications, and UserBlocks.
      5. Writes a non-PII AuditLog record.
    """
    now = timezone.now()
    summary: dict[str, Any] = {
        "user_id": str(user.id),
        "deleted_at": now.isoformat(),
        "recordings_deleted": 0,
        "media_assets_scheduled_for_purge": 0,
        "purge_jobs_enqueued": 0,
        "forum_posts_anonymized": 0,
        "playlists_deleted": 0,
        "notifications_deleted": 0,
    }

    # Remove avatar file from storage (best-effort, outside transaction rollback risk)
    if user.avatar:
        try:
            user.avatar.delete(save=False)
        except Exception:
            logger.exception("Failed to delete avatar file during GDPR deletion for user %s", user.id)
        user.avatar = None

    with transaction.atomic():
        # 1. Scrub PII and deactivate User
        user.deleted_at = now
        user.is_active = False
        user.username = f"deleted_{user.id.hex[:10]}"
        user.email = f"deleted_{user.id.hex}@deleted.invalid"
        user.first_name = ""
        user.last_name = ""
        user.bio = ""
        user.location = ""
        user.vpo_setup = ""
        user.website_url = ""
        user.youtube_url = ""
        user.profile_public_to_logged_in = False
        user.profile_public_to_guests = False
        user.owned_sample_set_ids = []
        user.storage_used_bytes = 0
        user.set_unusable_password()
        user.save()

        # Clear M2M owned_sample_sets if defined by catalog app
        if hasattr(user, "owned_sample_sets"):
            try:
                rel = getattr(user, "owned_sample_sets")
                if hasattr(rel, "clear"):
                    rel.clear()
            except (OperationalError, ProgrammingError):
                pass

        # Clean up social blocks involving this user
        UserBlock.objects.filter(models.Q(blocker=user) | models.Q(blocked=user)).delete()

        # 2. Mark recordings.Recording as deleted + schedule MediaAsset purge + enqueue purge_assets job
        Recording = _get_model("recordings", "Recording")
        MediaAsset = _get_model("media_pipeline", "MediaAsset")
        TranscodeJob = _get_model("media_pipeline", "TranscodeJob")

        rec_ids: list[Any] = []
        linked_asset_ids: set[Any] = set()

        if Recording is not None:
            try:
                rec_user_field = _find_user_fk_field(Recording, preferred=("uploader", "user", "author", "owner"))
                if rec_user_field:
                    rec_qs = Recording.objects.filter(**{rec_user_field: user})
                    rec_ids = list(rec_qs.values_list("pk", flat=True))

                    # Collect any direct FK/OneToOne fields from Recording -> MediaAsset
                    if MediaAsset is not None:
                        for f in Recording._meta.get_fields():
                            if isinstance(f, (models.ForeignKey, models.OneToOneField)):
                                rel_model = getattr(f, "related_model", None)
                                if rel_model is MediaAsset:
                                    ids = rec_qs.exclude(**{f"{f.name}__isnull": True}).values_list(
                                        f"{f.name}_id", flat=True
                                    )
                                    linked_asset_ids.update(ids)

                    rec_fields = _field_names(Recording)
                    update_kwargs: dict[str, Any] = {}
                    if "status" in rec_fields:
                        update_kwargs["status"] = "deleted"
                    if "deleted_at" in rec_fields:
                        update_kwargs["deleted_at"] = now
                    if update_kwargs:
                        summary["recordings_deleted"] = rec_qs.update(**update_kwargs)
            except (OperationalError, ProgrammingError):
                logger.exception("Error marking recordings deleted for user %s", user.id)

        asset_ids: list[Any] = []
        if MediaAsset is not None:
            try:
                asset_q = models.Q()
                asset_user_field = _find_user_fk_field(MediaAsset, preferred=("owner", "uploader", "user"))
                if asset_user_field:
                    asset_q |= models.Q(**{asset_user_field: user})

                if rec_ids:
                    for f in MediaAsset._meta.get_fields():
                        if isinstance(f, (models.ForeignKey, models.OneToOneField)):
                            rel_model = getattr(f, "related_model", None)
                            if Recording is not None and rel_model is Recording:
                                asset_q |= models.Q(**{f"{f.name}_id__in": rec_ids})

                if linked_asset_ids:
                    asset_q |= models.Q(pk__in=linked_asset_ids)

                if asset_q:
                    asset_fields = _field_names(MediaAsset)
                    asset_qs = MediaAsset.objects.filter(asset_q).distinct()
                    if "deleted_at" in asset_fields:
                        asset_qs = asset_qs.filter(deleted_at__isnull=True)
                    asset_ids = list(asset_qs.values_list("pk", flat=True))
                    asset_update: dict[str, Any] = {}
                    if "purge_after" in asset_fields:
                        asset_update["purge_after"] = now
                    if "purge_cold_archive" in asset_fields:
                        asset_update["purge_cold_archive"] = True
                    if asset_update and asset_ids:
                        summary["media_assets_scheduled_for_purge"] = MediaAsset.objects.filter(
                            pk__in=asset_ids
                        ).update(**asset_update)
                    else:
                        summary["media_assets_scheduled_for_purge"] = len(asset_ids)
            except (OperationalError, ProgrammingError):
                logger.exception("Error scheduling MediaAsset purge for user %s", user.id)

        if TranscodeJob is not None and (asset_ids or summary["recordings_deleted"] > 0):
            try:
                job_fields = {f.name: f for f in TranscodeJob._meta.get_fields()}
                type_field = next((k for k in ("job_type", "task_type", "kind") if k in job_fields), None)
                payload_field = next((k for k in ("payload", "params", "metadata", "extra") if k in job_fields), None)
                asset_fk = next(
                    (
                        f
                        for f in TranscodeJob._meta.get_fields()
                        if isinstance(f, models.ForeignKey)
                        and MediaAsset is not None
                        and getattr(f, "related_model", None) is MediaAsset
                    ),
                    None,
                )

                base_kwargs: dict[str, Any] = {}
                if type_field:
                    base_kwargs[type_field] = "purge_assets"
                if "status" in job_fields:
                    base_kwargs["status"] = "queued"

                payload_data = {
                    "user_id": str(user.id),
                    "asset_ids": [str(aid) for aid in asset_ids],
                    "purge_hot": True,
                    "purge_cold": True,
                    "reason": "gdpr_account_deletion",
                }
                if payload_field:
                    base_kwargs[payload_field] = payload_data

                # If asset FK is mandatory on TranscodeJob, enqueue one job per asset; otherwise one batch job.
                if asset_fk is not None and not asset_fk.null:
                    for aid in asset_ids:
                        per_asset_kwargs = dict(base_kwargs)
                        per_asset_kwargs[f"{asset_fk.name}_id"] = aid
                        if payload_field:
                            per_asset_kwargs[payload_field] = {
                                "user_id": str(user.id),
                                "asset_id": str(aid),
                                "purge_hot": True,
                                "purge_cold": True,
                                "reason": "gdpr_account_deletion",
                            }
                        TranscodeJob.objects.create(**per_asset_kwargs)
                        summary["purge_jobs_enqueued"] += 1
                else:
                    TranscodeJob.objects.create(**base_kwargs)
                    summary["purge_jobs_enqueued"] = 1
            except (OperationalError, ProgrammingError):
                logger.exception("Error enqueuing purge_assets TranscodeJob for user %s", user.id)

        # 3. Anonymize forum.ForumPost rows (keep body_markdown for thread coherence)
        ForumPost = _get_model("forum", "ForumPost")
        if ForumPost is not None:
            try:
                post_user_field = _find_user_fk_field(ForumPost, preferred=("author", "user", "created_by"))
                if post_user_field and "is_anonymized" in _field_names(ForumPost):
                    summary["forum_posts_anonymized"] = ForumPost.objects.filter(
                        **{post_user_field: user}
                    ).update(is_anonymized=True)
            except (OperationalError, ProgrammingError):
                logger.exception("Error anonymizing forum posts for user %s", user.id)

        # 4. Delete user's Playlists and Notifications
        for app_label in ("interactions", "recordings"):
            Playlist = _get_model(app_label, "Playlist")
            if Playlist is not None:
                try:
                    pl_user_field = _find_user_fk_field(Playlist, preferred=("owner", "user", "author", "created_by"))
                    if pl_user_field:
                        deleted_count, _ = Playlist.objects.filter(**{pl_user_field: user}).delete()
                        summary["playlists_deleted"] += deleted_count
                except (OperationalError, ProgrammingError):
                    logger.exception("Error deleting playlists for user %s", user.id)

        for app_label in ("interactions", "core"):
            Notification = _get_model(app_label, "Notification")
            if Notification is not None:
                try:
                    notif_user_field = _find_user_fk_field(Notification, preferred=("recipient", "user", "owner"))
                    if notif_user_field:
                        deleted_count, _ = Notification.objects.filter(**{notif_user_field: user}).delete()
                        summary["notifications_deleted"] += deleted_count
                except (OperationalError, ProgrammingError):
                    logger.exception("Error deleting notifications for user %s", user.id)

        # 5. Record GDPR deletion in AuditLog (without PII)
        record_audit_log(
            action="account.gdpr_delete",
            summary=f"GDPR account deletion completed for user {user.id}",
            actor=actor or user,
            target=user,
            target_type="user",
            target_id=str(user.id),
            details=summary,
            request=request,
        )

    return summary


def maybe_promote_trust_level(user: User) -> bool:
    """
    Promote a user from TL0 -> TL1 once they have at least
    SiteConfig.tl1_min_approved_items published recordings or approved forum posts.
    Returns True if promoted, False otherwise.
    """
    if user.trust_level >= 1 or user.is_banned or user.deleted_at is not None or not user.is_active:
        return False

    min_items = 2
    SiteConfig = _get_model("core", "SiteConfig")
    if SiteConfig is not None and hasattr(SiteConfig, "get_solo"):
        try:
            config = SiteConfig.get_solo()
            min_items = int(getattr(config, "tl1_min_approved_items", min_items) or min_items)
        except Exception:
            logger.exception("Failed loading SiteConfig for trust-level check")

    approved_count = 0

    Recording = _get_model("recordings", "Recording")
    if Recording is not None:
        try:
            rec_user_field = _find_user_fk_field(Recording, preferred=("uploader", "user", "author", "owner"))
            if rec_user_field:
                rec_fields = _field_names(Recording)
                filters: dict[str, Any] = {rec_user_field: user}
                if "status" in rec_fields:
                    filters["status"] = "published"
                if "deleted_at" in rec_fields:
                    filters["deleted_at__isnull"] = True
                approved_count += Recording.objects.filter(**filters).count()
        except (OperationalError, ProgrammingError):
            logger.exception("Error counting recordings for trust promotion of user %s", user.id)

    ForumPost = _get_model("forum", "ForumPost")
    if ForumPost is not None:
        try:
            post_user_field = _find_user_fk_field(ForumPost, preferred=("author", "user", "created_by"))
            if post_user_field:
                post_fields = _field_names(ForumPost)
                filters = {post_user_field: user}
                if "status" in post_fields:
                    filters["status"] = "published"
                if "is_hidden" in post_fields:
                    filters["is_hidden"] = False
                if "is_deleted" in post_fields:
                    filters["is_deleted"] = False
                if "deleted_at" in post_fields:
                    filters["deleted_at__isnull"] = True
                if "is_anonymized" in post_fields:
                    filters["is_anonymized"] = False
                approved_count += ForumPost.objects.filter(**filters).count()
        except (OperationalError, ProgrammingError):
            logger.exception("Error counting forum posts for trust promotion of user %s", user.id)

    if approved_count >= min_items:
        user.trust_level = 1
        user.save(update_fields=["trust_level"])
        record_audit_log(
            action="account.trust_level_promoted",
            summary=f"Auto-promoted {user.username} from TL0 to TL1 ({approved_count} approved items)",
            actor=None,
            target=user,
            target_type="user",
            target_id=str(user.id),
            details={"old_trust_level": 0, "new_trust_level": 1, "approved_items": approved_count},
        )
        return True

    return False
