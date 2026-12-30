"""Domain services for recordings: post-publish hooks, verified play counting, and soft deletion."""
from __future__ import annotations

import hashlib
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.recordings.models import PlayEvent, Recording
from apps.recordings.search import (
    SearchService,
    build_recording_search_text,
    ensure_fts5_table,
    normalize_text,
    rebuild_fts5_index,
    remove_recording_from_search_index,
    sync_recording_search_index,
)

logger = logging.getLogger(__name__)

_BOT_UA_MARKERS = (
    "bot",
    "crawler",
    "spider",
    "curl",
    "wget",
    "python-requests",
    "scrapy",
    "headless",
    "slurp",
    "lighthouse",
    "httpclient",
)

PLAY_DEDUP_WINDOW_HOURS = 6


def _get_client_ip(request) -> str:
    try:
        from apps.core.antispam import get_client_ip

        return get_client_ip(request)
    except ImportError:
        return (request.META.get("REMOTE_ADDR") or "").strip()


def _hash_ip(ip: str) -> str:
    material = f"{settings.SECRET_KEY}:vpo-play:{ip}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def on_recording_published(recording: Recording) -> None:
    """Post-publish lifecycle hook invoked by ``apps.media_pipeline.worker``.

    1. Stamps ``published_at`` if published and unset.
    2. Lazily auto-creates the linked Forum Topic via ``apps.forum.services.ensure_recording_topic``.
    3. Syncs the SQLite FTS5 search index.
    4. Checks whether the uploader qualifies for TL0 -> TL1 promotion.
    """
    if recording.status == Recording.STATUS_PUBLISHED and recording.published_at is None:
        recording.published_at = timezone.now()
        recording.save(update_fields=["published_at"])

    # Auto-create linked Forum Topic unless deferred (e.g. historical bulk import)
    if not getattr(recording, "suppress_auto_forum_topic", False):
        try:
            from apps.forum.services import ensure_recording_topic

            ensure_recording_topic(recording)
        except ImportError:
            logger.debug("apps.forum.services.ensure_recording_topic not yet available")
        except Exception:  # noqa: BLE001
            logger.exception("Failed ensuring forum topic for recording %s", recording.pk)

    # Sync FTS5 search index
    try:
        sync_recording_search_index(recording)
    except Exception:  # noqa: BLE001
        logger.exception("Failed syncing search index for recording %s", recording.pk)

    # Check uploader trust-level auto-promotion
    if recording.uploader_id:
        try:
            from apps.accounts.services import maybe_promote_trust_level

            maybe_promote_trust_level(recording.uploader)
        except ImportError:
            logger.debug("apps.accounts.services.maybe_promote_trust_level not available")
        except Exception:  # noqa: BLE001
            logger.exception(
                "Failed checking trust level promotion for uploader %s",
                recording.uploader_id,
            )


def record_verified_play(recording: Recording, request) -> bool:
    """Record a deduplicated play event and atomically increment ``Recording.play_count``.

    Returns True if the play was counted, False if rejected (bot/unpublished) or deduplicated.
    """
    if recording.status != Recording.STATUS_PUBLISHED or recording.deleted_at is not None:
        return False

    ua = (request.META.get("HTTP_USER_AGENT") or "").strip().lower()
    if not ua or any(marker in ua for marker in _BOT_UA_MARKERS):
        return False

    client_ip = _get_client_ip(request)
    ip_hash = _hash_ip(client_ip)
    cutoff = timezone.now() - timedelta(hours=PLAY_DEDUP_WINDOW_HOURS)

    user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None

    recent_qs = PlayEvent.objects.filter(recording=recording, created_at__gte=cutoff)
    if user is not None:
        already_counted = recent_qs.filter(Q(user=user) | Q(ip_hash=ip_hash)).exists()
    else:
        already_counted = recent_qs.filter(ip_hash=ip_hash).exists()

    if already_counted:
        return False

    session_key = ""
    if hasattr(request, "session") and request.session is not None:
        session_key = (request.session.session_key or "")[:64]

    with transaction.atomic():
        PlayEvent.objects.create(
            recording=recording,
            user=user,
            ip_hash=ip_hash,
            session_key=session_key,
        )
        Recording.objects.filter(pk=recording.pk).update(play_count=F("play_count") + 1)

    return True


@transaction.atomic
def soft_delete_recording(recording: Recording, actor, request=None) -> int:
    """Soft-delete a recording, schedule delayed MediaAsset purge, and log to AuditLog.

    Returns the number of MediaAssets scheduled for delayed purge.
    """
    from apps.core.models import AuditLog, SiteConfig
    from apps.media_pipeline.models import MediaAsset

    now = timezone.now()
    try:
        retention_days = max(1, int(SiteConfig.get_solo().soft_delete_retention_days))
    except Exception:  # noqa: BLE001
        retention_days = 14
    purge_after = now + timedelta(days=retention_days)

    recording.status = Recording.STATUS_DELETED
    recording.deleted_at = now
    recording.save(update_fields=["status", "deleted_at"])

    scheduled_assets = MediaAsset.objects.filter(
        recording=recording,
        deleted_at__isnull=True,
    ).update(purge_after=purge_after)

    remove_recording_from_search_index(recording.pk)

    AuditLog.record(
        actor=actor,
        action="recording.soft_delete",
        target_type="recording",
        target_id=str(recording.pk),
        summary=(
            f"Soft-deleted recording '{recording.title}' ({recording.pk}); "
            f"scheduled {scheduled_assets} media asset(s) for purge after {retention_days}d."
        ),
        metadata={
            "recording_id": str(recording.pk),
            "title": recording.title,
            "uploader_id": str(recording.uploader_id),
            "scheduled_assets": scheduled_assets,
            "purge_after": purge_after.isoformat(),
        },
        request=request,
    )
    return scheduled_assets


__all__ = [
    "SearchService",
    "build_recording_search_text",
    "ensure_fts5_table",
    "normalize_text",
    "on_recording_published",
    "rebuild_fts5_index",
    "record_verified_play",
    "remove_recording_from_search_index",
    "soft_delete_recording",
    "sync_recording_search_index",
]
