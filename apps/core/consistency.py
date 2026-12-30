"""Comprehensive, fail-safe system consistency & data corruption verification engine.

Each check runs isolated inside ``try/except Exception`` so a failure in one subsystem
never aborts the remaining checks. Safe automated repairs are gated strictly behind
``repair=True``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from pathlib import Path
from typing import Any, Callable

from django.apps import apps as django_apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from apps.core.models import AuditLog, ConsistencyCheckRun, ModerationItem, SiteConfig

logger = logging.getLogger("apps.core")

MAX_DETAILS_PER_CHECK = 200
SHA256_CHUNK_SIZE = 64 * 1024


@dataclass
class CheckResult:
    """Structured result emitted by an individual consistency check."""

    id: str
    status: str  # "ok" | "warn" | "error"
    issues_count: int = 0
    repaired_count: int = 0
    summary: str = ""
    details: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "issues_count": int(self.issues_count),
            "repaired_count": int(self.repaired_count),
            "summary": self.summary,
            "details": list(self.details),
        }


def _append_detail(details: list[dict[str, Any]], item: dict[str, Any]) -> None:
    if len(details) < MAX_DETAILS_PER_CHECK:
        details.append(item)


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(SHA256_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, TypeError, AttributeError):
        return None


def _get_model_safe(app_label: str, model_name: str):
    try:
        return django_apps.get_model(app_label, model_name)
    except LookupError:
        return None


def _run_isolated_check(check_id: str, fn: Callable[[], CheckResult]) -> CheckResult:
    """Run a single check function isolated from unexpected exceptions."""
    try:
        result = fn()
        if not isinstance(result, CheckResult):
            raise TypeError(f"Check {check_id} returned invalid result type {type(result)!r}")
        return result
    except Exception as exc:  # noqa: BLE001
        logger.exception("Consistency check '%s' raised an unexpected error", check_id)
        return CheckResult(
            id=check_id,
            status="error",
            issues_count=1,
            repaired_count=0,
            summary=f"Check failed with {type(exc).__name__}: {exc}",
            details=[{"kind": "check_exception", "exception": type(exc).__name__, "error": str(exc)}],
        )


# =============================================================================
# Check 1: Database Engine Integrity
# =============================================================================


def check_db_integrity(*, repair: bool = False) -> CheckResult:
    """Verify SQLite B-tree/schema integrity or PostgreSQL index validity."""
    del repair  # Low-level DB corruption must never be auto-repaired blindly
    vendor = connection.vendor

    if vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA integrity_check(50);")
            rows = cursor.fetchall()
        if rows == [("ok",)]:
            return CheckResult(
                id="db_integrity",
                status="ok",
                issues_count=0,
                repaired_count=0,
                summary="SQLite PRAGMA integrity_check passed.",
            )
        details: list[dict[str, Any]] = []
        for row in rows:
            _append_detail(details, {"kind": "sqlite_integrity_error", "message": str(row[0])})
        return CheckResult(
            id="db_integrity",
            status="error",
            issues_count=len(rows),
            repaired_count=0,
            summary=f"SQLite PRAGMA integrity_check reported {len(rows)} corruption issue(s).",
            details=details,
        )

    if vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT n.nspname, c.relname, i.indisvalid, i.indisready
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE NOT i.indisvalid OR NOT i.indisready;
                """
            )
            rows = cursor.fetchall()
        if not rows:
            return CheckResult(
                id="db_integrity",
                status="ok",
                issues_count=0,
                repaired_count=0,
                summary="PostgreSQL index validity check passed (all indexes valid and ready).",
            )
        details = []
        for schema, index_name, is_valid, is_ready in rows:
            _append_detail(
                details,
                {
                    "kind": "postgres_invalid_index",
                    "schema": str(schema),
                    "index": str(index_name),
                    "indisvalid": bool(is_valid),
                    "indisready": bool(is_ready),
                },
            )
        return CheckResult(
            id="db_integrity",
            status="error",
            issues_count=len(rows),
            repaired_count=0,
            summary=f"PostgreSQL reported {len(rows)} invalid or non-ready index(es).",
            details=details,
        )

    return CheckResult(
        id="db_integrity",
        status="ok",
        issues_count=0,
        repaired_count=0,
        summary=f"Database vendor {vendor!r}: no engine-specific integrity check defined.",
    )


# =============================================================================
# Check 2: Media Storage Integrity & Orphaned Files
# =============================================================================


def _resolve_asset_storage(asset):
    from apps.media_pipeline.models import MediaAsset
    from apps.media_pipeline.storage import (
        LocalColdArchive,
        LocalStorage,
        S3ColdArchive,
        S3Storage,
        SFTPColdArchive,
        get_cold_archive,
        get_hot_storage,
    )

    if asset.storage_tier == MediaAsset.TIER_COLD:
        if asset.storage_backend == MediaAsset.BACKEND_LOCAL:
            return LocalColdArchive()
        if asset.storage_backend == MediaAsset.BACKEND_SFTP:
            return SFTPColdArchive()
        if asset.storage_backend == MediaAsset.BACKEND_S3:
            return S3ColdArchive()
        return get_cold_archive()

    if asset.storage_backend == MediaAsset.BACKEND_LOCAL:
        return LocalStorage()
    if asset.storage_backend == MediaAsset.BACKEND_S3:
        return S3Storage()
    return get_hot_storage()


def _verify_asset_sha256(asset, storage) -> tuple[bool, str]:
    from apps.media_pipeline.storage import LocalColdArchive, LocalStorage, safe_local_path

    expected_hex = (asset.sha256 or "").strip().lower()
    if not expected_hex:
        return True, ""

    if isinstance(storage, (LocalStorage, LocalColdArchive)):
        local_path = safe_local_path(storage.root, asset.object_key)
        actual_hex = _sha256_path(local_path)
    else:
        with tempfile.TemporaryDirectory(prefix="vpo_verify_") as tmp_dir:
            tmp_file = Path(tmp_dir) / "asset.bin"
            storage.get_to_file(asset.object_key, tmp_file)
            actual_hex = _sha256_path(tmp_file)

    if actual_hex.lower() != expected_hex:
        return False, actual_hex.lower()
    return True, actual_hex.lower()


def _scan_local_orphans(
    root: Path,
    active_keys: set[str],
    *,
    tier: str,
    allow_active_sha256_sidecar: bool = False,
) -> list[dict[str, Any]]:
    orphans: list[dict[str, Any]] = []
    if not root.is_dir():
        return orphans

    root_resolved = root.resolve()
    for path in root_resolved.rglob("*"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(root_resolved)
            # Ignore hidden temp files such as .part uploads or OS dotfiles
            if any(part.startswith(".") for part in rel.parts):
                continue
            rel_key = rel.as_posix()
            if allow_active_sha256_sidecar and rel_key.endswith(".sha256"):
                base_key = rel_key[:-7]
                if base_key in active_keys:
                    continue
            if rel_key not in active_keys:
                orphans.append(
                    {
                        "kind": "orphaned_local_file",
                        "tier": tier,
                        "object_key": rel_key,
                        "size_bytes": path.stat().st_size,
                    }
                )
        except OSError:
            continue
    return orphans


def check_media_storage_integrity(
    *,
    repair: bool = False,
    verify_checksums: bool = False,
) -> CheckResult:
    """Verify active MediaAssets exist with matching sizes (and optional SHA-256) and scan local orphans."""
    del repair  # Never destructively delete storage files automatically
    from apps.media_pipeline.models import MediaAsset
    from apps.media_pipeline.storage import LocalColdArchive, LocalStorage, safe_local_path

    details: list[dict[str, Any]] = []
    error_count = 0
    warn_count = 0
    checked_assets = 0

    active_hot_local_keys: set[str] = set()
    active_cold_local_keys: set[str] = set()

    assets_qs = MediaAsset.objects.filter(deleted_at__isnull=True).order_by("created_at")
    for asset in assets_qs.iterator(chunk_size=200):
        checked_assets += 1
        norm_key = (asset.object_key or "").lstrip("/")
        if asset.storage_backend == MediaAsset.BACKEND_LOCAL:
            if asset.storage_tier == MediaAsset.TIER_COLD:
                active_cold_local_keys.add(norm_key)
            else:
                active_hot_local_keys.add(norm_key)

        try:
            storage = _resolve_asset_storage(asset)
            if hasattr(storage, "head"):
                meta = storage.head(asset.object_key)
                if meta is None:
                    error_count += 1
                    _append_detail(
                        details,
                        {
                            "kind": "missing_file",
                            "asset_id": str(asset.id),
                            "recording_id": str(asset.recording_id),
                            "role": asset.role,
                            "tier": asset.storage_tier,
                            "object_key": asset.object_key,
                        },
                    )
                    continue
                if int(meta.size_bytes) != int(asset.size_bytes):
                    error_count += 1
                    _append_detail(
                        details,
                        {
                            "kind": "size_mismatch",
                            "asset_id": str(asset.id),
                            "recording_id": str(asset.recording_id),
                            "role": asset.role,
                            "object_key": asset.object_key,
                            "expected_size": int(asset.size_bytes),
                            "actual_size": int(meta.size_bytes),
                        },
                    )
                    continue
            elif isinstance(storage, LocalColdArchive):
                path = safe_local_path(storage.root, asset.object_key)
                if path.is_symlink() or not path.is_file():
                    error_count += 1
                    _append_detail(
                        details,
                        {
                            "kind": "missing_file",
                            "asset_id": str(asset.id),
                            "recording_id": str(asset.recording_id),
                            "role": asset.role,
                            "tier": asset.storage_tier,
                            "object_key": asset.object_key,
                        },
                    )
                    continue
                actual_size = path.stat().st_size
                if actual_size != int(asset.size_bytes):
                    error_count += 1
                    _append_detail(
                        details,
                        {
                            "kind": "size_mismatch",
                            "asset_id": str(asset.id),
                            "recording_id": str(asset.recording_id),
                            "role": asset.role,
                            "object_key": asset.object_key,
                            "expected_size": int(asset.size_bytes),
                            "actual_size": actual_size,
                        },
                    )
                    continue
            else:
                # Remote cold archive (SFTP / S3ColdArchive)
                matched = storage.exists_and_matches(
                    asset.object_key,
                    int(asset.size_bytes),
                    expected_sha256=None,
                )
                if not matched:
                    error_count += 1
                    _append_detail(
                        details,
                        {
                            "kind": "missing_or_size_mismatch",
                            "asset_id": str(asset.id),
                            "recording_id": str(asset.recording_id),
                            "role": asset.role,
                            "tier": asset.storage_tier,
                            "object_key": asset.object_key,
                            "expected_size": int(asset.size_bytes),
                        },
                    )
                    continue

            if verify_checksums and asset.sha256:
                ok_sha, actual_sha = _verify_asset_sha256(asset, storage)
                if not ok_sha:
                    error_count += 1
                    _append_detail(
                        details,
                        {
                            "kind": "checksum_mismatch",
                            "asset_id": str(asset.id),
                            "recording_id": str(asset.recording_id),
                            "role": asset.role,
                            "object_key": asset.object_key,
                            "expected_sha256": asset.sha256.strip().lower(),
                            "actual_sha256": actual_sha,
                        },
                    )
        except Exception as exc:  # noqa: BLE001
            error_count += 1
            _append_detail(
                details,
                {
                    "kind": "storage_check_error",
                    "asset_id": str(asset.id),
                    "object_key": asset.object_key,
                    "error": str(exc),
                },
            )

    # Scan local hot and cold storage roots for orphaned files
    local_media_root = getattr(settings, "LOCAL_MEDIA_ROOT", None)
    if local_media_root:
        hot_orphans = _scan_local_orphans(
            Path(local_media_root),
            active_hot_local_keys,
            tier=MediaAsset.TIER_HOT,
            allow_active_sha256_sidecar=False,
        )
        warn_count += len(hot_orphans)
        for orphan in hot_orphans:
            _append_detail(details, orphan)

    local_cold_root = getattr(settings, "LOCAL_COLD_ARCHIVE_ROOT", None)
    if local_cold_root:
        cold_orphans = _scan_local_orphans(
            Path(local_cold_root),
            active_cold_local_keys,
            tier=MediaAsset.TIER_COLD,
            allow_active_sha256_sidecar=True,
        )
        warn_count += len(cold_orphans)
        for orphan in cold_orphans:
            _append_detail(details, orphan)

    total_issues = error_count + warn_count
    if error_count > 0:
        status = "error"
    elif warn_count > 0:
        status = "warn"
    else:
        status = "ok"

    sha_note = " (with SHA-256 verification)" if verify_checksums else ""
    summary = (
        f"Checked {checked_assets} active media asset(s){sha_note}: "
        f"{error_count} storage/checksum error(s), {warn_count} orphaned local file(s)."
    )
    return CheckResult(
        id="media_storage_integrity",
        status=status,
        issues_count=total_issues,
        repaired_count=0,
        summary=summary,
        details=details,
    )


# =============================================================================
# Check 3: Recording Pipeline Invariants
# =============================================================================


def check_recording_pipeline_invariants(*, repair: bool = False) -> CheckResult:
    """Verify published recordings have streams, processing recordings aren't stuck, and archives exist."""
    del repair
    from apps.media_pipeline.models import MediaAsset, TranscodeJob
    from apps.recordings.models import Recording

    details: list[dict[str, Any]] = []
    error_count = 0
    warn_count = 0

    # 1. Published recordings missing playable stream (Opus or AAC)
    recs_with_streams = set(
        MediaAsset.objects.filter(
            role__in=(MediaAsset.ROLE_STREAM_OPUS, MediaAsset.ROLE_STREAM_AAC),
            deleted_at__isnull=True,
        ).values_list("recording_id", flat=True)
    )
    published_qs = Recording.objects.filter(
        status=Recording.STATUS_PUBLISHED,
        deleted_at__isnull=True,
    ).only("id", "title", "audio_codec_info")

    published_list = list(published_qs)
    for rec in published_list:
        if rec.id not in recs_with_streams:
            error_count += 1
            _append_detail(
                details,
                {
                    "kind": "published_missing_stream",
                    "recording_id": str(rec.id),
                    "title": rec.title[:120],
                },
            )

    # 2. Processing recordings older than 30 minutes with no active queued/running job
    cutoff = timezone.now() - timedelta(minutes=30)
    active_job_rec_ids = set(
        TranscodeJob.objects.filter(
            recording_id__isnull=False,
            status__in=(TranscodeJob.STATUS_QUEUED, TranscodeJob.STATUS_RUNNING),
        ).values_list("recording_id", flat=True)
    )
    stuck_processing = Recording.objects.filter(
        status=Recording.STATUS_PROCESSING,
        deleted_at__isnull=True,
        created_at__lt=cutoff,
    ).only("id", "title", "created_at")

    for rec in stuck_processing:
        if rec.id not in active_job_rec_ids:
            warn_count += 1
            _append_detail(
                details,
                {
                    "kind": "stuck_processing_recording",
                    "recording_id": str(rec.id),
                    "title": rec.title[:120],
                    "created_at": rec.created_at.isoformat(),
                },
            )

    # 3. Lossless cold archive verification when SiteConfig.archive_lossless_flac is enabled
    site_cfg = SiteConfig.get_solo()
    if bool(site_cfg.archive_lossless_flac):
        verified_archive_rec_ids = set(
            MediaAsset.objects.filter(
                role=MediaAsset.ROLE_ARCHIVE_FLAC,
                archive_verified=True,
                deleted_at__isnull=True,
            ).values_list("recording_id", flat=True)
        )
        raw_asset_rec_ids = set(
            MediaAsset.objects.filter(role=MediaAsset.ROLE_RAW).values_list(
                "recording_id", flat=True
            )
        )
        unverified_archive_rec_ids = set(
            MediaAsset.objects.filter(
                role=MediaAsset.ROLE_ARCHIVE_FLAC,
                archive_verified=False,
                deleted_at__isnull=True,
            ).values_list("recording_id", flat=True)
        )
        pending_archive_rec_ids = set(
            TranscodeJob.objects.filter(
                recording_id__isnull=False,
                job_type__in=(TranscodeJob.JOB_ARCHIVE_RETRY, TranscodeJob.JOB_TRANSCODE),
                status__in=(TranscodeJob.STATUS_QUEUED, TranscodeJob.STATUS_RUNNING),
            ).values_list("recording_id", flat=True)
        )

        for rec in published_list:
            if rec.id in verified_archive_rec_ids or rec.id in pending_archive_rec_ids:
                continue
            codec_info = rec.audio_codec_info if isinstance(rec.audio_codec_info, dict) else {}
            expected_archive = (
                bool(codec_info.get("is_lossless"))
                or rec.id in raw_asset_rec_ids
                or rec.id in unverified_archive_rec_ids
            )
            if expected_archive:
                warn_count += 1
                _append_detail(
                    details,
                    {
                        "kind": "missing_verified_archive_flac",
                        "recording_id": str(rec.id),
                        "title": rec.title[:120],
                    },
                )

    total_issues = error_count + warn_count
    if error_count > 0:
        status = "error"
    elif warn_count > 0:
        status = "warn"
    else:
        status = "ok"

    return CheckResult(
        id="recording_pipeline_invariants",
        status=status,
        issues_count=total_issues,
        repaired_count=0,
        summary=(
            f"Pipeline invariants: {error_count} published recording(s) missing stream, "
            f"{warn_count} stuck/unarchived warning(s)."
        ),
        details=details,
    )


# =============================================================================
# Check 4: Media Job Queue Health
# =============================================================================


def check_media_job_health(*, repair: bool = False) -> CheckResult:
    """Detect stale running TranscodeJobs (>30m) and dead-lettered jobs; reclaim stale on repair."""
    from apps.media_pipeline.models import TranscodeJob
    from apps.media_pipeline.worker import reclaim_stale_running_jobs

    now = timezone.now()
    cutoff = now - timedelta(minutes=30)

    stale_jobs = list(
        TranscodeJob.objects.filter(status=TranscodeJob.STATUS_RUNNING).filter(
            Q(locked_at__lt=cutoff) | Q(locked_at__isnull=True, created_at__lt=cutoff)
        )
    )
    dead_jobs = list(TranscodeJob.objects.filter(status=TranscodeJob.STATUS_DEAD))

    details: list[dict[str, Any]] = []
    for job in stale_jobs:
        _append_detail(
            details,
            {
                "kind": "stale_running_job",
                "job_id": str(job.id),
                "job_type": job.job_type,
                "worker_id": job.worker_id,
                "attempts": job.attempts,
                "max_attempts": job.max_attempts,
                "locked_at": job.locked_at.isoformat() if job.locked_at else None,
            },
        )
    for job in dead_jobs:
        _append_detail(
            details,
            {
                "kind": "dead_job",
                "job_id": str(job.id),
                "job_type": job.job_type,
                "recording_id": str(job.recording_id) if job.recording_id else None,
                "attempts": job.attempts,
            },
        )

    repaired_count = 0
    if repair and stale_jobs:
        repaired_count = reclaim_stale_running_jobs(stale_minutes=30)

    unrepaired_stale = max(0, len(stale_jobs) - repaired_count)
    total_issues = len(stale_jobs) + len(dead_jobs)

    if unrepaired_stale > 0:
        status = "error"
    elif total_issues > 0:
        status = "warn"
    else:
        status = "ok"

    return CheckResult(
        id="media_job_health",
        status=status,
        issues_count=total_issues,
        repaired_count=repaired_count,
        summary=(
            f"Media jobs: {len(stale_jobs)} stale running job(s) "
            f"({repaired_count} reclaimed), {len(dead_jobs)} dead job(s)."
        ),
        details=details,
    )


# =============================================================================
# Check 5: Denormalized Counters & Sponsorship State
# =============================================================================


def check_denormalized_counters_and_sponsorships(*, repair: bool = False) -> CheckResult:
    """Verify storage usage, sponsorship expiry/bonus quota, and all denormalized counts."""
    from apps.catalog.models import SampleSet
    from apps.forum.models import ForumPost, ForumTopic
    from apps.interactions.models import Reaction
    from apps.media_pipeline.models import MediaAsset
    from apps.recordings.models import PlayEvent, Recording
    from apps.sponsorships.models import UserSponsorship
    from apps.sponsorships.services import (
        get_grace_period_days,
        get_highest_active_sponsorship,
        sync_user_supporter_benefits,
    )

    User = get_user_model()
    details: list[dict[str, Any]] = []
    issues_count = 0
    repaired_count = 0

    # 5a. User.storage_used_bytes vs sum of active hot MediaAsset.size_bytes
    hot_usage_by_user: dict[Any, int] = {
        row["recording__uploader_id"]: int(row["total"] or 0)
        for row in MediaAsset.objects.filter(
            deleted_at__isnull=True,
            storage_tier=MediaAsset.TIER_HOT,
        )
        .values("recording__uploader_id")
        .annotate(total=Sum("size_bytes"))
    }
    for user in User.objects.only("id", "username", "storage_used_bytes").iterator(chunk_size=200):
        expected_bytes = hot_usage_by_user.get(user.id, 0)
        stored_bytes = int(user.storage_used_bytes or 0)
        if stored_bytes != expected_bytes:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "user_storage_drift",
                    "user_id": str(user.id),
                    "username": user.username,
                    "stored": stored_bytes,
                    "expected": expected_bytes,
                },
            )
            if repair:
                User.objects.filter(pk=user.pk).update(storage_used_bytes=expected_bytes)
                repaired_count += 1

    # 5b. Overdue UserSponsorship rows & User.supporter_bonus_quota_bytes drift
    grace_days = get_grace_period_days()
    sponsorship_cutoff = timezone.now() - timedelta(days=grace_days)
    overdue_sponsorships = list(
        UserSponsorship.objects.select_related("user", "tier").filter(
            status__in=(UserSponsorship.STATUS_ACTIVE, UserSponsorship.STATUS_GRACE),
            current_period_end__isnull=False,
            current_period_end__lt=sponsorship_cutoff,
        )
    )
    expired_user_ids: set[Any] = set()
    for sp in overdue_sponsorships:
        issues_count += 1
        expired_user_ids.add(sp.user_id)
        _append_detail(
            details,
            {
                "kind": "overdue_sponsorship",
                "sponsorship_id": str(sp.id),
                "user_id": str(sp.user_id),
                "status": sp.status,
                "current_period_end": sp.current_period_end.isoformat() if sp.current_period_end else None,
            },
        )
        if repair:
            UserSponsorship.objects.filter(pk=sp.pk).update(status=UserSponsorship.STATUS_EXPIRED)
            repaired_count += 1

    active_sp_user_ids = set(
        UserSponsorship.objects.filter(
            status__in=(UserSponsorship.STATUS_ACTIVE, UserSponsorship.STATUS_GRACE)
        ).values_list("user_id", flat=True)
    )
    candidate_supporter_ids = active_sp_user_ids | expired_user_ids
    supporter_users = User.objects.filter(
        Q(supporter_bonus_quota_bytes__gt=0)
        | Q(supporter_bonus_quota_bytes__lt=0)
        | Q(pk__in=candidate_supporter_ids)
    ).only("id", "username", "supporter_bonus_quota_bytes", "storage_quota_bytes", "is_banned", "deleted_at")

    for user in supporter_users.iterator(chunk_size=200):
        highest = get_highest_active_sponsorship(user)
        expected_bonus = highest.tier.bonus_storage_bytes if highest is not None else 0
        stored_bonus = int(user.supporter_bonus_quota_bytes or 0)
        if stored_bonus != expected_bonus:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "supporter_bonus_quota_drift",
                    "user_id": str(user.id),
                    "username": user.username,
                    "stored": stored_bonus,
                    "expected": expected_bonus,
                },
            )
            if repair:
                sync_user_supporter_benefits(user)
                repaired_count += 1
        elif repair and user.id in expired_user_ids:
            sync_user_supporter_benefits(user)

    # 5c. Recording.play_count vs PlayEvent count
    plays_by_rec: dict[Any, int] = {
        row["recording_id"]: int(row["c"])
        for row in PlayEvent.objects.values("recording_id").annotate(c=Count("id"))
    }
    # 5d. Recording.reaction_count vs Reaction count
    reactions_by_rec: dict[str, int] = {
        str(row["target_id"]): int(row["c"])
        for row in Reaction.objects.filter(target_type=Reaction.TARGET_RECORDING)
        .values("target_id")
        .annotate(c=Count("id"))
    }
    # 5e. Recording.comment_count vs visible ForumPost count
    comments_by_rec: dict[Any, int] = {
        row["topic__recording_id"]: int(row["c"])
        for row in ForumPost.objects.filter(
            topic__recording_id__isnull=False,
            topic__deleted_at__isnull=True,
            deleted_at__isnull=True,
            is_pending_mod=False,
        )
        .values("topic__recording_id")
        .annotate(c=Count("id"))
    }

    for rec in Recording.objects.only("id", "play_count", "reaction_count", "comment_count").iterator(
        chunk_size=200
    ):
        updates: dict[str, int] = {}
        expected_plays = plays_by_rec.get(rec.id, 0)
        if int(rec.play_count or 0) != expected_plays:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "recording_play_count_drift",
                    "recording_id": str(rec.id),
                    "stored": int(rec.play_count or 0),
                    "expected": expected_plays,
                },
            )
            updates["play_count"] = expected_plays

        expected_reactions = reactions_by_rec.get(str(rec.id), 0)
        if int(rec.reaction_count or 0) != expected_reactions:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "recording_reaction_count_drift",
                    "recording_id": str(rec.id),
                    "stored": int(rec.reaction_count or 0),
                    "expected": expected_reactions,
                },
            )
            updates["reaction_count"] = expected_reactions

        expected_comments = comments_by_rec.get(rec.id, 0)
        if int(rec.comment_count or 0) != expected_comments:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "recording_comment_count_drift",
                    "recording_id": str(rec.id),
                    "stored": int(rec.comment_count or 0),
                    "expected": expected_comments,
                },
            )
            updates["comment_count"] = expected_comments

        if repair and updates:
            Recording.objects.filter(pk=rec.pk).update(**updates)
            repaired_count += len(updates)

    # 5f. ForumTopic.post_count vs visible ForumPost count
    posts_by_topic: dict[Any, int] = {
        row["topic_id"]: int(row["c"])
        for row in ForumPost.objects.filter(
            deleted_at__isnull=True,
            is_pending_mod=False,
        )
        .values("topic_id")
        .annotate(c=Count("id"))
    }
    for topic in ForumTopic.objects.only("id", "post_count").iterator(chunk_size=200):
        expected_posts = posts_by_topic.get(topic.id, 0)
        if int(topic.post_count or 0) != expected_posts:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "forum_topic_post_count_drift",
                    "topic_id": str(topic.id),
                    "stored": int(topic.post_count or 0),
                    "expected": expected_posts,
                },
            )
            if repair:
                ForumTopic.objects.filter(pk=topic.pk).update(post_count=expected_posts)
                repaired_count += 1

    # 5g. ForumPost.reaction_count vs Reaction count
    reactions_by_post: dict[str, int] = {
        str(row["target_id"]): int(row["c"])
        for row in Reaction.objects.filter(target_type=Reaction.TARGET_FORUM_POST)
        .values("target_id")
        .annotate(c=Count("id"))
    }
    for post in ForumPost.objects.only("id", "reaction_count").iterator(chunk_size=200):
        expected_post_rx = reactions_by_post.get(str(post.id), 0)
        if int(post.reaction_count or 0) != expected_post_rx:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "forum_post_reaction_count_drift",
                    "post_id": str(post.id),
                    "stored": int(post.reaction_count or 0),
                    "expected": expected_post_rx,
                },
            )
            if repair:
                ForumPost.objects.filter(pk=post.pk).update(reaction_count=expected_post_rx)
                repaired_count += 1

    # 5h. SampleSet.reaction_count vs Reaction count
    reactions_by_ss: dict[str, int] = {
        str(row["target_id"]): int(row["c"])
        for row in Reaction.objects.filter(target_type=Reaction.TARGET_SAMPLE_SET)
        .values("target_id")
        .annotate(c=Count("id"))
    }
    for ss in SampleSet._base_manager.only("id", "reaction_count").iterator(chunk_size=200):
        expected_ss_rx = reactions_by_ss.get(str(ss.id), 0)
        if int(ss.reaction_count or 0) != expected_ss_rx:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "sample_set_reaction_count_drift",
                    "sample_set_id": str(ss.id),
                    "stored": int(ss.reaction_count or 0),
                    "expected": expected_ss_rx,
                },
            )
            if repair:
                SampleSet._base_manager.filter(pk=ss.pk).update(reaction_count=expected_ss_rx)
                repaired_count += 1

    status = "warn" if issues_count > 0 else "ok"
    return CheckResult(
        id="denormalized_counters_and_sponsorships",
        status=status,
        issues_count=issues_count,
        repaired_count=repaired_count,
        summary=(
            f"Counters & sponsorships: {issues_count} drift/expiry issue(s) found, "
            f"{repaired_count} repaired."
        ),
        details=details,
    )


# =============================================================================
# Check 6: Cross-References, Account Security Invariants & JSON Sanity
# =============================================================================


def check_cross_references_and_json_sanity(*, repair: bool = False) -> CheckResult:
    """Verify banned/deleted user invariants, polymorphic target references, and JSON fields."""
    from apps.catalog.models import SampleSet
    from apps.forum.models import ForumPost
    from apps.interactions.models import DirectMessage, Reaction
    from apps.recordings.models import Recording

    User = get_user_model()
    details: list[dict[str, Any]] = []
    unrepaired_errors = 0
    issues_count = 0
    repaired_count = 0

    # 6a. User security invariant: is_banned=True or deleted_at!=None must never have is_active=True
    bad_users = list(
        User.objects.filter(Q(is_banned=True) | Q(deleted_at__isnull=False), is_active=True).only(
            "id", "username", "is_banned", "deleted_at", "is_active"
        )
    )
    for user in bad_users:
        issues_count += 1
        _append_detail(
            details,
            {
                "kind": "banned_or_deleted_user_active",
                "user_id": str(user.id),
                "username": user.username,
                "is_banned": bool(user.is_banned),
                "deleted_at": user.deleted_at.isoformat() if user.deleted_at else None,
            },
        )
        if repair:
            User.objects.filter(pk=user.pk).update(is_active=False)
            repaired_count += 1
        else:
            unrepaired_errors += 1

    # 6b. ModerationItem.target_id and Reaction.target_id UUID & orphan checks
    target_models = {
        "recording": Recording,
        "forum_post": ForumPost,
        "sample_set": SampleSet,
        "user": User,
        "dm": DirectMessage,
    }

    def _audit_polymorphic_refs(qs, kind_prefix: str) -> None:
        nonlocal issues_count
        by_type: dict[str, list[tuple[Any, uuid.UUID]]] = {}
        for row_id, target_type, target_id in qs.values_list("id", "target_type", "target_id"):
            parsed = _parse_uuid(target_id)
            if parsed is None:
                issues_count += 1
                _append_detail(
                    details,
                    {
                        "kind": f"invalid_{kind_prefix}_target_uuid",
                        "record_id": str(row_id),
                        "target_type": target_type,
                        "target_id": str(target_id),
                    },
                )
                continue
            by_type.setdefault(target_type, []).append((row_id, parsed))

        for target_type, entries in by_type.items():
            model_cls = target_models.get(target_type)
            if model_cls is None:
                for row_id, parsed in entries:
                    issues_count += 1
                    _append_detail(
                        details,
                        {
                            "kind": f"unknown_{kind_prefix}_target_type",
                            "record_id": str(row_id),
                            "target_type": target_type,
                            "target_id": str(parsed),
                        },
                    )
                continue

            unique_ids = {parsed for _, parsed in entries}
            existing_ids = set(
                model_cls._base_manager.filter(pk__in=unique_ids).values_list("pk", flat=True)
            )
            for row_id, parsed in entries:
                if parsed not in existing_ids:
                    issues_count += 1
                    _append_detail(
                        details,
                        {
                            "kind": f"orphaned_{kind_prefix}_target",
                            "record_id": str(row_id),
                            "target_type": target_type,
                            "target_id": str(parsed),
                        },
                    )

    _audit_polymorphic_refs(ModerationItem.objects.all(), "moderation")
    _audit_polymorphic_refs(Reaction.objects.all(), "reaction")

    # 6c. User.owned_sample_set_ids JSON sanity
    for user in User.objects.only("id", "username", "owned_sample_set_ids").iterator(chunk_size=200):
        raw_val = user.owned_sample_set_ids
        if not isinstance(raw_val, list):
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "corrupt_owned_sample_set_ids",
                    "user_id": str(user.id),
                    "username": user.username,
                    "reason": f"expected list, got {type(raw_val).__name__}",
                },
            )
            if repair:
                User.objects.filter(pk=user.pk).update(owned_sample_set_ids=[])
                repaired_count += 1
            continue

        cleaned_ids: list[str] = []
        seen: set[str] = set()
        has_invalid = False
        for elem in raw_val:
            parsed = _parse_uuid(elem) if isinstance(elem, str) else None
            if parsed is None:
                has_invalid = True
                continue
            canonical = str(parsed)
            if canonical not in seen:
                seen.add(canonical)
                cleaned_ids.append(canonical)

        if has_invalid:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "corrupt_owned_sample_set_ids",
                    "user_id": str(user.id),
                    "username": user.username,
                    "reason": "contains non-UUID element(s)",
                },
            )
            if repair:
                User.objects.filter(pk=user.pk).update(owned_sample_set_ids=cleaned_ids)
                repaired_count += 1

    # 6d. Recording.waveform_peaks JSON sanity (must be list of finite numbers)
    for rec in Recording.objects.only("id", "title", "waveform_peaks").iterator(chunk_size=200):
        peaks = rec.waveform_peaks
        if not isinstance(peaks, list):
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "corrupt_waveform_peaks",
                    "recording_id": str(rec.id),
                    "reason": f"expected list, got {type(peaks).__name__}",
                },
            )
            if repair:
                Recording.objects.filter(pk=rec.pk).update(waveform_peaks=[])
                repaired_count += 1
            continue

        bad_entries = 0
        sanitized: list[float] = []
        for elem in peaks:
            if (
                isinstance(elem, (int, float))
                and not isinstance(elem, bool)
                and math.isfinite(float(elem))
            ):
                sanitized.append(float(elem))
            else:
                bad_entries += 1
                sanitized.append(0.0)

        if bad_entries > 0:
            issues_count += 1
            _append_detail(
                details,
                {
                    "kind": "corrupt_waveform_peaks",
                    "recording_id": str(rec.id),
                    "bad_entries": bad_entries,
                },
            )
            if repair:
                Recording.objects.filter(pk=rec.pk).update(waveform_peaks=sanitized)
                repaired_count += 1

    if unrepaired_errors > 0:
        status = "error"
    elif issues_count > 0:
        status = "warn"
    else:
        status = "ok"

    return CheckResult(
        id="cross_references_and_json_sanity",
        status=status,
        issues_count=issues_count,
        repaired_count=repaired_count,
        summary=(
            f"Cross-references & JSON sanity: {issues_count} issue(s) found, "
            f"{repaired_count} repaired."
        ),
        details=details,
    )


# =============================================================================
# Check 7: Search Index Synchronization
# =============================================================================


def check_search_index_sync(*, repair: bool = False) -> CheckResult:
    """Compare SQLite FTS5 recordings_fts rows against active published Recordings."""
    from apps.recordings.models import Recording
    from apps.recordings.search import ensure_fts5_table, rebuild_fts5_index

    if connection.vendor != "sqlite":
        return CheckResult(
            id="search_index_sync",
            status="ok",
            issues_count=0,
            repaired_count=0,
            summary=f"Database vendor {connection.vendor!r}: search index is dynamic (no FTS5 table).",
        )

    if not ensure_fts5_table():
        return CheckResult(
            id="search_index_sync",
            status="warn",
            issues_count=1,
            repaired_count=0,
            summary="SQLite FTS5 virtual table is unavailable.",
            details=[{"kind": "fts5_unavailable"}],
        )

    published_ids = {
        str(pk)
        for pk in Recording.objects.filter(
            status=Recording.STATUS_PUBLISHED,
            deleted_at__isnull=True,
        ).values_list("pk", flat=True)
    }

    with connection.cursor() as cursor:
        cursor.execute("SELECT recording_id FROM recordings_fts;")
        fts_rows = [str(row[0]) for row in cursor.fetchall()]

    non_uuid_ids: list[str] = []
    duplicate_ids: list[str] = []
    valid_fts_ids: set[str] = set()

    for raw_id in fts_rows:
        parsed = _parse_uuid(raw_id)
        if parsed is None:
            non_uuid_ids.append(raw_id)
            continue
        canonical = str(parsed)
        if canonical in valid_fts_ids:
            duplicate_ids.append(canonical)
        else:
            valid_fts_ids.add(canonical)

    orphaned_ids = sorted(valid_fts_ids - published_ids)
    missing_ids = sorted(published_ids - valid_fts_ids)

    details: list[dict[str, Any]] = []
    for bad in non_uuid_ids:
        _append_detail(details, {"kind": "fts_non_uuid_entry", "recording_id": bad})
    for dup in duplicate_ids:
        _append_detail(details, {"kind": "fts_duplicate_entry", "recording_id": dup})
    for orphan in orphaned_ids:
        _append_detail(details, {"kind": "fts_orphaned_entry", "recording_id": orphan})
    for missing in missing_ids:
        _append_detail(details, {"kind": "fts_missing_recording", "recording_id": missing})

    issues_count = len(non_uuid_ids) + len(duplicate_ids) + len(orphaned_ids) + len(missing_ids)
    repaired_count = 0

    if issues_count > 0 and repair:
        rebuild_fts5_index()
        repaired_count = issues_count

    status = "warn" if issues_count > 0 else "ok"
    return CheckResult(
        id="search_index_sync",
        status=status,
        issues_count=issues_count,
        repaired_count=repaired_count,
        summary=(
            f"SQLite FTS5 sync ({len(fts_rows)} indexed vs {len(published_ids)} published): "
            f"{len(missing_ids)} missing, {len(orphaned_ids)} orphaned, "
            f"{len(non_uuid_ids)} non-UUID, {len(duplicate_ids)} duplicate"
            + (f" ({repaired_count} rebuilt)." if repaired_count else ".")
        ),
        details=details,
    )


# =============================================================================
# Check 8: Database Backup Heartbeat Health
# =============================================================================


def check_backup_heartbeat_health(*, repair: bool = False) -> CheckResult:
    """Verify DB_BACKUP_HEARTBEAT_PATH JSON freshness and status when configured or present."""
    del repair
    target = (
        str(getattr(settings, "DB_BACKUP_TARGET", "") or "").strip()
        or str(getattr(settings, "RESTIC_REPOSITORY", "") or "").strip()
        or str(getattr(settings, "BORG_REPO", "") or "").strip()
    )
    hb_setting = str(getattr(settings, "DB_BACKUP_HEARTBEAT_PATH", "") or "").strip()
    hb_path = (
        Path(hb_setting)
        if hb_setting
        else (Path(settings.BASE_DIR) / "data" / "db_backup_heartbeat.json")
    )
    if not hb_path.is_absolute():
        hb_path = Path(settings.BASE_DIR) / hb_path

    max_age_hours = int(getattr(settings, "DB_BACKUP_MAX_AGE_HOURS", 36) or 36)

    if not target and not hb_path.is_file():
        return CheckResult(
            id="backup_heartbeat_health",
            status="warn",
            issues_count=1,
            repaired_count=0,
            summary="No DB backup target configured and no heartbeat file found (local dev).",
            details=[{"kind": "backup_not_configured", "heartbeat_path": str(hb_path)}],
        )

    if target and not hb_path.is_file():
        return CheckResult(
            id="backup_heartbeat_health",
            status="error",
            issues_count=1,
            repaired_count=0,
            summary=f"DB backup target configured, but heartbeat file is missing at {hb_path}.",
            details=[{"kind": "missing_heartbeat", "heartbeat_path": str(hb_path)}],
        )

    try:
        payload = json.loads(hb_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return CheckResult(
            id="backup_heartbeat_health",
            status="error",
            issues_count=1,
            repaired_count=0,
            summary=f"Backup heartbeat file at {hb_path} is unreadable or corrupt JSON ({exc}).",
            details=[{"kind": "corrupt_heartbeat", "heartbeat_path": str(hb_path), "error": str(exc)}],
        )

    if not isinstance(payload, dict) or payload.get("status") != "ok":
        raw_status = payload.get("status") if isinstance(payload, dict) else "malformed"
        return CheckResult(
            id="backup_heartbeat_health",
            status="error",
            issues_count=1,
            repaired_count=0,
            summary=f"Backup heartbeat status is unhealthy ({raw_status!r}) at {hb_path}.",
            details=[{"kind": "unhealthy_heartbeat", "heartbeat_path": str(hb_path), "status": raw_status}],
        )

    ts_raw = str(payload.get("timestamp_utc", "") or "").strip()
    if not ts_raw:
        return CheckResult(
            id="backup_heartbeat_health",
            status="error",
            issues_count=1,
            repaired_count=0,
            summary=f"Backup heartbeat missing timestamp_utc at {hb_path}.",
            details=[{"kind": "invalid_heartbeat_timestamp", "heartbeat_path": str(hb_path)}],
        )

    try:
        ts_norm = ts_raw[:-1] + "+00:00" if ts_raw.endswith("Z") else ts_raw
        parsed_ts = datetime.fromisoformat(ts_norm)
        if parsed_ts.tzinfo is None:
            parsed_ts = parsed_ts.replace(tzinfo=dt_timezone.utc)
    except ValueError as exc:
        return CheckResult(
            id="backup_heartbeat_health",
            status="error",
            issues_count=1,
            repaired_count=0,
            summary=f"Backup heartbeat has unparseable timestamp_utc ({ts_raw!r}): {exc}",
            details=[
                {
                    "kind": "invalid_heartbeat_timestamp",
                    "heartbeat_path": str(hb_path),
                    "timestamp_utc": ts_raw,
                }
            ],
        )

    age_hours = (datetime.now(dt_timezone.utc) - parsed_ts).total_seconds() / 3600.0
    if age_hours > max_age_hours:
        return CheckResult(
            id="backup_heartbeat_health",
            status="error",
            issues_count=1,
            repaired_count=0,
            summary=(
                f"Backup heartbeat is stale ({age_hours:.1f}h old > {max_age_hours}h max) at {hb_path}."
            ),
            details=[
                {
                    "kind": "stale_heartbeat",
                    "heartbeat_path": str(hb_path),
                    "age_hours": round(age_hours, 2),
                    "max_age_hours": max_age_hours,
                }
            ],
        )

    tool = str(payload.get("backup_tool", "") or "unknown").strip()
    return CheckResult(
        id="backup_heartbeat_health",
        status="ok",
        issues_count=0,
        repaired_count=0,
        summary=(
            f"Backup heartbeat is fresh ({max(0.0, age_hours):.1f}h old, "
            f"tool={tool}, max={max_age_hours}h)."
        ),
    )


# =============================================================================
# Top-Level Orchestration & Async Enqueue API
# =============================================================================


def run_consistency_check(
    *,
    run_obj: ConsistencyCheckRun | None = None,
    repair: bool = False,
    verify_checksums: bool = False,
    trigger: str = ConsistencyCheckRun.TRIGGER_CLI,
    triggered_by=None,
) -> ConsistencyCheckRun:
    """Execute all 8 isolated consistency checks, persist report, audit log, and structured logs."""
    now = timezone.now()
    resolved_actor = (
        triggered_by
        if (triggered_by is not None and getattr(triggered_by, "is_authenticated", True))
        else None
    )

    if run_obj is None:
        run_obj = ConsistencyCheckRun.objects.create(
            status=ConsistencyCheckRun.STATUS_RUNNING,
            trigger=trigger,
            triggered_by=resolved_actor,
            repair_mode=bool(repair),
            verify_checksums=bool(verify_checksums),
            started_at=now,
        )
    else:
        run_obj.status = ConsistencyCheckRun.STATUS_RUNNING
        run_obj.repair_mode = bool(repair)
        run_obj.verify_checksums = bool(verify_checksums)
        run_obj.error_message = ""
        run_obj.started_at = now
        if resolved_actor is not None and run_obj.triggered_by_id is None:
            run_obj.triggered_by = resolved_actor
        run_obj.save(
            update_fields=[
                "status",
                "repair_mode",
                "verify_checksums",
                "error_message",
                "started_at",
                "triggered_by",
            ]
        )

    try:
        check_specs: list[tuple[str, Callable[[], CheckResult]]] = [
            ("db_integrity", lambda: check_db_integrity(repair=repair)),
            (
                "media_storage_integrity",
                lambda: check_media_storage_integrity(
                    repair=repair,
                    verify_checksums=verify_checksums,
                ),
            ),
            (
                "recording_pipeline_invariants",
                lambda: check_recording_pipeline_invariants(repair=repair),
            ),
            ("media_job_health", lambda: check_media_job_health(repair=repair)),
            (
                "denormalized_counters_and_sponsorships",
                lambda: check_denormalized_counters_and_sponsorships(repair=repair),
            ),
            (
                "cross_references_and_json_sanity",
                lambda: check_cross_references_and_json_sanity(repair=repair),
            ),
            ("search_index_sync", lambda: check_search_index_sync(repair=repair)),
            ("backup_heartbeat_health", lambda: check_backup_heartbeat_health(repair=repair)),
        ]

        results = [_run_isolated_check(check_id, fn) for check_id, fn in check_specs]

        total_issues = sum(r.issues_count for r in results)
        total_repaired = sum(r.repaired_count for r in results)
        statuses = {r.status for r in results}

        if "error" in statuses:
            final_status = ConsistencyCheckRun.STATUS_ERRORS
        elif "warn" in statuses:
            final_status = ConsistencyCheckRun.STATUS_WARNINGS
        else:
            final_status = ConsistencyCheckRun.STATUS_OK

        checks_summary = {
            r.id: {
                "status": r.status,
                "issues_count": r.issues_count,
                "repaired_count": r.repaired_count,
                "summary": r.summary,
            }
            for r in results
        }
        report_json = [r.to_dict() for r in results]

        run_obj.status = final_status
        run_obj.issues_found = total_issues
        run_obj.issues_repaired = total_repaired
        run_obj.checks_summary = checks_summary
        run_obj.report_json = report_json
        run_obj.completed_at = timezone.now()
        run_obj.save(
            update_fields=[
                "status",
                "issues_found",
                "issues_repaired",
                "checks_summary",
                "report_json",
                "completed_at",
            ]
        )

        summary_msg = (
            f"Consistency check ({run_obj.trigger}, repair={run_obj.repair_mode}, "
            f"checksums={run_obj.verify_checksums}) finished with status={final_status}: "
            f"{total_issues} issue(s) found, {total_repaired} repaired."
        )
        if final_status == ConsistencyCheckRun.STATUS_ERRORS:
            logger.error("%s [run_id=%s]", summary_msg, run_obj.id)
        elif final_status == ConsistencyCheckRun.STATUS_WARNINGS:
            logger.warning("%s [run_id=%s]", summary_msg, run_obj.id)
        else:
            logger.info("%s [run_id=%s]", summary_msg, run_obj.id)

        try:
            AuditLog.record(
                actor=run_obj.triggered_by,
                action="core.consistency_check",
                target_type="consistency_check_run",
                target_id=str(run_obj.id),
                summary=summary_msg,
                metadata={
                    "status": final_status,
                    "trigger": run_obj.trigger,
                    "repair_mode": run_obj.repair_mode,
                    "verify_checksums": run_obj.verify_checksums,
                    "issues_found": total_issues,
                    "issues_repaired": total_repaired,
                },
            )
        except Exception:  # noqa: BLE001
            logger.exception("Failed recording AuditLog for ConsistencyCheckRun %s", run_obj.id)

        return run_obj
    except Exception as exc:  # noqa: BLE001
        logger.exception("ConsistencyCheckRun %s failed catastrophically", run_obj.id)
        run_obj.status = ConsistencyCheckRun.STATUS_FAILED
        run_obj.error_message = str(exc)
        run_obj.completed_at = timezone.now()
        run_obj.save(update_fields=["status", "error_message", "completed_at"])
        return run_obj


def enqueue_consistency_check(
    *,
    repair: bool = False,
    verify_checksums: bool = False,
    trigger: str = ConsistencyCheckRun.TRIGGER_ADMIN,
    triggered_by=None,
):
    """Create a queued ConsistencyCheckRun and enqueue an async TranscodeJob for the media worker."""
    from apps.media_pipeline.models import TranscodeJob

    resolved_actor = (
        triggered_by
        if (triggered_by is not None and getattr(triggered_by, "is_authenticated", True))
        else None
    )

    with transaction.atomic():
        run = ConsistencyCheckRun.objects.create(
            status=ConsistencyCheckRun.STATUS_QUEUED,
            trigger=trigger,
            triggered_by=resolved_actor,
            repair_mode=bool(repair),
            verify_checksums=bool(verify_checksums),
        )
        job = TranscodeJob.objects.create(
            recording=None,
            job_type=TranscodeJob.JOB_CONSISTENCY_CHECK,
            status=TranscodeJob.STATUS_QUEUED,
            max_attempts=2,
            payload={
                "run_id": str(run.id),
                "repair": bool(repair),
                "verify_checksums": bool(verify_checksums),
                "trigger": trigger,
            },
        )

    try:
        AuditLog.record(
            actor=resolved_actor,
            action="core.consistency_check_enqueued",
            target_type="consistency_check_run",
            target_id=str(run.id),
            summary=(
                f"Enqueued async consistency check ({trigger}, repair={bool(repair)}, "
                f"checksums={bool(verify_checksums)}) as job {job.id}."
            ),
            metadata={
                "job_id": str(job.id),
                "trigger": trigger,
                "repair_mode": bool(repair),
                "verify_checksums": bool(verify_checksums),
            },
        )
    except Exception:  # noqa: BLE001
        logger.exception("Failed recording AuditLog for enqueued ConsistencyCheckRun %s", run.id)

    return run, job
