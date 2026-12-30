"""Database-backed background worker for FFmpeg transcoding, verified cold archival, and purges."""
from __future__ import annotations

import logging
import mimetypes
import os
import shutil
import signal
import socket
import time
import traceback
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

from django.apps import apps as django_apps
from django.conf import settings
from django.db import close_old_connections, connection, models, transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from apps.media_pipeline.ffmpeg_processor import (
    FFmpegError,
    InvalidAudioError,
    check_not_silent,
    encode_aac_m4a,
    encode_lossless_flac,
    encode_opus_webm,
    extract_waveform_peaks,
    measure_lufs,
    probe_audio,
    sha256_file,
)
from apps.media_pipeline.models import MediaAsset, TranscodeJob
from apps.media_pipeline.storage import (
    IMMUTABLE_CACHE_CONTROL,
    LocalColdArchive,
    LocalStorage,
    S3ColdArchive,
    S3Storage,
    SFTPColdArchive,
    StorageError,
    get_cold_archive,
    get_hot_storage,
)

logger = logging.getLogger(__name__)

ALLOWED_AUDIO_EXTENSIONS = frozenset(
    {
        ".wav",
        ".flac",
        ".aiff",
        ".aif",
        ".mp3",
        ".ogg",
        ".opus",
        ".m4a",
        ".aac",
        ".webm",
        ".wma",
        ".wv",
    }
)


class PermanentJobError(Exception):
    """Error indicating a job failed permanently and should not be retried."""


def _safe_raw_suffix(object_key: str) -> str:
    """Derive a safe audio file extension strictly from a validated object_key."""
    suffix = Path(object_key or "").suffix.lower()
    if suffix in ALLOWED_AUDIO_EXTENSIONS:
        return suffix
    return ".audio"


def _enforce_raw_size_ceiling(
    raw_asset: MediaAsset,
    raw_storage: Any,
    cfg: Any | None,
) -> None:
    """Reject unexpectedly huge raw objects before downloading them into TRANSCODE_TMP_DIR."""
    max_upload_mb = max(1, _cfg_int(cfg, "max_upload_mb", 250))
    max_raw_bytes = max_upload_mb * 1024 * 1024 * 2

    if raw_asset.size_bytes and raw_asset.size_bytes > max_raw_bytes:
        raise PermanentJobError(
            f"Raw asset size ({raw_asset.size_bytes} bytes) exceeds worker safety ceiling ({max_raw_bytes} bytes)"
        )

    meta = raw_storage.head(raw_asset.object_key)
    if meta is not None and meta.size_bytes > max_raw_bytes:
        raise PermanentJobError(
            f"Stored raw object size ({meta.size_bytes} bytes) exceeds worker safety ceiling ({max_raw_bytes} bytes)"
        )


def sweep_orphaned_transcode_dirs(max_age_seconds: int = 7200) -> int:
    """Remove stale temporary working directories in TRANSCODE_TMP_DIR older than ``max_age_seconds``."""
    tmp_root = Path(getattr(settings, "TRANSCODE_TMP_DIR", Path("/tmp/virtual_pipe_organ_transcode")))
    if not tmp_root.is_dir():
        return 0

    cutoff = time.time() - max_age_seconds
    removed = 0
    for entry in tmp_root.iterdir():
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue

    if removed:
        logger.info("Swept %d orphaned transcode work director(ies) from %s", removed, tmp_root)
    return removed


def _default_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def get_site_config() -> Any | None:
    """Fetch the SiteConfig singleton defensively if apps.core is installed."""
    try:
        site_config_cls = django_apps.get_model("core", "SiteConfig")
    except LookupError:
        return None
    for method_name in ("get_solo", "load", "get_active", "get_instance"):
        getter = getattr(site_config_cls, method_name, None)
        if callable(getter):
            try:
                return getter()
            except Exception:  # noqa: BLE001
                logger.debug("SiteConfig.%s() failed; falling back", method_name, exc_info=True)
    try:
        return site_config_cls.objects.first()
    except Exception:  # noqa: BLE001
        return None


def _cfg_bool(cfg: Any | None, attr: str, default: bool) -> bool:
    if cfg is None:
        return default
    val = getattr(cfg, attr, default)
    return default if val is None else bool(val)


def _cfg_int(cfg: Any | None, attr: str, default: int) -> int:
    if cfg is None:
        return default
    val = getattr(cfg, attr, default)
    try:
        return int(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def _get_recording_uploader(recording: Any) -> Any | None:
    for attr in ("uploader", "user", "organist", "author"):
        owner = getattr(recording, attr, None)
        if owner is not None:
            return owner
    return None


def _uploader_fk_name(recording_cls: type[models.Model]) -> str | None:
    field_names = {f.name for f in recording_cls._meta.get_fields()}
    for candidate in ("uploader", "user", "organist", "author"):
        if candidate in field_names:
            return candidate
    return None


def recalculate_user_storage_bytes(user: Any | None) -> int:
    """Recalculate and persist ``user.storage_used_bytes`` from active MediaAssets."""
    if user is None or not hasattr(user, "storage_used_bytes"):
        return 0
    try:
        recording_cls = django_apps.get_model("recordings", "Recording")
    except LookupError:
        return 0
    fk_name = _uploader_fk_name(recording_cls)
    if not fk_name:
        return 0

    total = (
        MediaAsset.objects.filter(
            **{f"recording__{fk_name}": user},
            storage_tier=MediaAsset.TIER_HOT,
            deleted_at__isnull=True,
        ).aggregate(total=Sum("size_bytes"))["total"]
        or 0
    )
    user.storage_used_bytes = int(total)
    user.save(update_fields=["storage_used_bytes"])
    return int(total)


def _record_moderation_item(recording: Any, reason: str, notes: str) -> None:
    """Create a ModerationItem audit record for flagged audio if the model exists."""
    mod_model = None
    for app_label in ("core", "interactions", "recordings", "moderation"):
        try:
            mod_model = django_apps.get_model(app_label, "ModerationItem")
            break
        except LookupError:
            continue
    if mod_model is None:
        logger.warning(
            "ModerationItem model not found; skipping moderation record for recording %s (%s)",
            recording.pk,
            reason,
        )
        return

    field_names = {f.name for f in mod_model._meta.get_fields()}
    kwargs: dict[str, Any] = {}

    if "recording" in field_names:
        kwargs["recording"] = recording
    elif "content_type" in field_names and "object_id" in field_names:
        from django.contrib.contenttypes.models import ContentType

        kwargs["content_type"] = ContentType.objects.get_for_model(recording)
        kwargs["object_id"] = str(recording.pk)
    elif "target_type" in field_names and "target_id" in field_names:
        kwargs["target_type"] = "recording"
        kwargs["target_id"] = str(recording.pk)

    if "reason" in field_names:
        kwargs["reason"] = reason
    if "notes" in field_names:
        kwargs["notes"] = notes
    elif "details" in field_names:
        kwargs["details"] = notes
    elif "description" in field_names:
        kwargs["description"] = notes

    uploader = _get_recording_uploader(recording)
    if uploader is not None:
        if "reported_user" in field_names:
            kwargs["reported_user"] = uploader
        elif "user" in field_names and "reporter" not in field_names:
            kwargs["user"] = uploader

    try:
        mod_model.objects.create(**kwargs)
    except Exception:  # noqa: BLE001
        logger.exception(
            "Failed to create ModerationItem for recording %s (reason=%s)",
            recording.pk,
            reason,
        )


def _set_recording_fields(recording: Any, values: dict[str, Any]) -> None:
    """Safely assign and save only fields present on the Recording model."""
    fields_by_name = {f.name: f for f in recording._meta.concrete_fields}
    update_fields: list[str] = []

    for name, val in values.items():
        field = fields_by_name.get(name)
        if field is None:
            continue
        if isinstance(field, (models.IntegerField, models.PositiveIntegerField)):
            if val is not None:
                val = int(round(float(val)))
        elif isinstance(field, (models.CharField, models.TextField)) and isinstance(val, dict):
            # Format structured codec info concisely if the Recording field is text-based
            codec = str(val.get("codec", "unknown")).upper()
            sr = val.get("sample_rate") or 0
            ch = val.get("channels") or 0
            sr_str = f"{sr / 1000:.1f}kHz" if sr else ""
            val = " ".join(part for part in (codec, sr_str, f"{ch}ch" if ch else "") if part)
            max_len = getattr(field, "max_length", None)
            if max_len:
                val = val[:max_len]
        setattr(recording, name, val)
        update_fields.append(name)

    if update_fields:
        recording.save(update_fields=update_fields)


def _call_on_recording_published(recording: Any) -> None:
    """Invoke apps.recordings.services.on_recording_published(recording) if available."""
    try:
        from apps.recordings.services import on_recording_published
    except ImportError:
        logger.debug("apps.recordings.services.on_recording_published not available")
        return
    try:
        on_recording_published(recording)
    except Exception:  # noqa: BLE001
        logger.exception("on_recording_published hook failed for recording %s", recording.pk)


def _resolve_backend_for_asset(asset: MediaAsset):
    """Return the storage backend instance matching an asset's tier and recorded backend."""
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


def reclaim_stale_running_jobs(stale_minutes: int = 30) -> int:
    """Reclaim TranscodeJobs stuck in STATUS_RUNNING longer than ``stale_minutes``.

    Resets jobs with remaining retries back to STATUS_QUEUED, or marks them
    STATUS_DEAD when ``attempts >= max_attempts``.
    """
    now = timezone.now()
    cutoff = now - timedelta(minutes=max(1, int(stale_minutes)))
    stale_jobs = list(
        TranscodeJob.objects.select_related("recording")
        .filter(status=TranscodeJob.STATUS_RUNNING)
        .filter(Q(locked_at__lt=cutoff) | Q(locked_at__isnull=True, created_at__lt=cutoff))
    )
    reclaimed = 0

    for job in stale_jobs:
        note = (
            f"[{now.isoformat()}] Reclaimed stale running job "
            f"(previous worker={job.worker_id or 'unknown'}, locked_at={job.locked_at})"
        )
        prefix = f"{job.error_log}\n" if job.error_log else ""
        new_log = f"{prefix}{note}"

        with transaction.atomic():
            if job.attempts >= job.max_attempts:
                updated = TranscodeJob.objects.filter(
                    id=job.id,
                    status=TranscodeJob.STATUS_RUNNING,
                ).update(
                    status=TranscodeJob.STATUS_DEAD,
                    completed_at=now,
                    error_log=new_log,
                )
                if updated:
                    reclaimed += 1
                    if (
                        job.job_type == TranscodeJob.JOB_TRANSCODE
                        and job.recording is not None
                        and getattr(job.recording, "status", "") not in ("published", "pending_mod")
                    ):
                        _set_recording_fields(job.recording, {"status": "failed"})
            else:
                updated = TranscodeJob.objects.filter(
                    id=job.id,
                    status=TranscodeJob.STATUS_RUNNING,
                ).update(
                    status=TranscodeJob.STATUS_QUEUED,
                    locked_at=None,
                    worker_id="",
                    run_after=now,
                    error_log=new_log,
                )
                if updated:
                    reclaimed += 1

    if reclaimed:
        logger.warning(
            "Reclaimed %d stale running TranscodeJob(s) older than %d minute(s)",
            reclaimed,
            stale_minutes,
        )
    return reclaimed


def claim_next_job(worker_id: str | None = None) -> TranscodeJob | None:
    """Atomically claim the next due queued TranscodeJob.

    Uses ``SELECT ... FOR UPDATE SKIP LOCKED`` on PostgreSQL and an atomic
    conditional ``UPDATE`` on SQLite WAL.
    """
    reclaim_stale_running_jobs()
    wid = worker_id or _default_worker_id()
    now = timezone.now()

    if connection.vendor == "postgresql":
        with transaction.atomic():
            job = (
                TranscodeJob.objects.select_for_update(skip_locked=True)
                .select_related("recording")
                .filter(status=TranscodeJob.STATUS_QUEUED, run_after__lte=now)
                .order_by("priority", "run_after", "created_at")
                .first()
            )
            if job is None:
                return None
            job.status = TranscodeJob.STATUS_RUNNING
            job.worker_id = wid
            job.locked_at = now
            job.attempts += 1
            job.save(update_fields=["status", "worker_id", "locked_at", "attempts"])
            return job

    # SQLite WAL / other databases: optimistic atomic conditional UPDATE
    candidate_ids = list(
        TranscodeJob.objects.filter(
            status=TranscodeJob.STATUS_QUEUED,
            run_after__lte=now,
        )
        .order_by("priority", "run_after", "created_at")
        .values_list("id", flat=True)[:10]
    )
    for candidate_id in candidate_ids:
        with transaction.atomic():
            updated = TranscodeJob.objects.filter(
                id=candidate_id,
                status=TranscodeJob.STATUS_QUEUED,
            ).update(
                status=TranscodeJob.STATUS_RUNNING,
                worker_id=wid,
                locked_at=now,
                attempts=F("attempts") + 1,
            )
        if updated:
            return TranscodeJob.objects.select_related("recording").get(id=candidate_id)
    return None


def _get_active_raw_asset(job: TranscodeJob) -> MediaAsset:
    """Locate the active raw upload MediaAsset for a job."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    raw_asset_id = payload.get("raw_asset_id")
    qs = MediaAsset.objects.filter(role=MediaAsset.ROLE_RAW, deleted_at__isnull=True)
    if raw_asset_id:
        try:
            parsed_raw_id = uuid.UUID(str(raw_asset_id))
        except (ValueError, TypeError, AttributeError):
            logger.warning(
                "Ignoring malformed raw_asset_id %r in payload of job %s",
                raw_asset_id,
                job.id,
            )
        else:
            asset = qs.filter(id=parsed_raw_id).first()
            if asset is not None:
                return asset
    if job.recording_id:
        asset = qs.filter(recording_id=job.recording_id).order_by("-created_at").first()
        if asset is not None:
            return asset
    raise PermanentJobError(f"No active raw MediaAsset found for job {job.id}")


def _archive_to_cold_storage(
    recording: Any,
    raw_asset: MediaAsset,
    raw_path: Path,
    work_dir: Path,
    is_lossless: bool,
    threads: int,
    delete_raw_after_archive: bool,
) -> tuple[bool, str]:
    """Convert lossless audio to FLAC (or keep lossy original as-is) and push+verify to cold archive.

    Raw hot storage is NEVER deleted unless ``put_and_verify`` explicitly returns ``True``.
    """
    cold_archive = get_cold_archive()
    hot_storage = _resolve_backend_for_asset(raw_asset)

    if is_lossless:
        archive_path = work_dir / "master.flac"
        encode_lossless_flac(raw_path, archive_path, threads=threads)
        archive_ext = ".flac"
        archive_mime = "audio/flac"
    else:
        archive_path = raw_path
        archive_ext = raw_path.suffix.lower() or ".audio"
        archive_mime = (
            raw_asset.mime_type
            or mimetypes.guess_type(raw_path.name)[0]
            or "application/octet-stream"
        )

    archive_sha256 = sha256_file(archive_path)
    archive_size = archive_path.stat().st_size
    archive_key = f"recordings/{recording.pk}/master{archive_ext}"

    verified, detail = cold_archive.put_and_verify(
        archive_key,
        archive_path,
        archive_sha256,
    )
    if not verified:
        logger.warning(
            "Cold archive verification failed for recording %s (%s); preserving raw hot asset %s",
            recording.pk,
            detail,
            raw_asset.object_key,
        )
        return False, detail

    # Verified on cold storage — record MediaAsset and only then optionally delete raw hot upload
    MediaAsset.objects.update_or_create(
        recording=recording,
        role=MediaAsset.ROLE_ARCHIVE_FLAC,
        deleted_at__isnull=True,
        defaults={
            "storage_tier": MediaAsset.TIER_COLD,
            "storage_backend": cold_archive.backend_name,
            "object_key": archive_key,
            "original_filename": f"{recording.pk}{archive_ext}",
            "mime_type": archive_mime,
            "size_bytes": archive_size,
            "sha256": archive_sha256,
            "archive_verified": True,
        },
    )

    if delete_raw_after_archive:
        try:
            hot_storage.delete(raw_asset.object_key)
        except Exception:  # noqa: BLE001
            logger.exception(
                "Failed to delete raw hot object %s after verified cold archive",
                raw_asset.object_key,
            )
        else:
            raw_asset.deleted_at = timezone.now()
            raw_asset.save(update_fields=["deleted_at"])

    return True, "verified"


def _enqueue_archive_retry(recording: Any, raw_asset: MediaAsset, error_detail: str) -> None:
    """Enqueue a delayed archive_retry job if one is not already queued."""
    already_queued = TranscodeJob.objects.filter(
        recording=recording,
        job_type=TranscodeJob.JOB_ARCHIVE_RETRY,
        status__in=[TranscodeJob.STATUS_QUEUED, TranscodeJob.STATUS_RUNNING],
    ).exists()
    if already_queued:
        return
    TranscodeJob.objects.create(
        recording=recording,
        job_type=TranscodeJob.JOB_ARCHIVE_RETRY,
        status=TranscodeJob.STATUS_QUEUED,
        max_attempts=5,
        payload={
            "raw_asset_id": str(raw_asset.id),
            "last_error": error_detail,
        },
        run_after=timezone.now() + timedelta(minutes=5),
    )


def process_transcode_and_archive(job: TranscodeJob) -> None:
    """Full transcode + waveform + LUFS + verified cold-archive pipeline for a recording."""
    if job.recording is None:
        raise PermanentJobError(f"Transcode job {job.id} has no associated recording")

    recording = job.recording
    raw_asset = _get_active_raw_asset(job)
    cfg = get_site_config()

    enable_aac = _cfg_bool(cfg, "enable_aac_fallback", True)
    archive_flac = _cfg_bool(cfg, "archive_lossless_flac", True)
    delete_raw_after = _cfg_bool(cfg, "delete_raw_after_cold_archive", True)
    hold_tl0_for_mod = _cfg_bool(cfg, "hold_tl0_uploads_for_mod", True)
    opus_bitrate = _cfg_int(cfg, "opus_bitrate_kbps", 192)
    aac_bitrate = _cfg_int(cfg, "aac_bitrate_kbps", 256)
    threads = max(1, int(getattr(settings, "TRANSCODE_FFMPEG_THREADS", 1)))

    hot_storage = get_hot_storage()
    raw_storage = _resolve_backend_for_asset(raw_asset)

    tmp_root = Path(getattr(settings, "TRANSCODE_TMP_DIR", Path("/tmp/virtual_pipe_organ_transcode")))
    work_dir = tmp_root / str(job.id)
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        try:
            _enforce_raw_size_ceiling(raw_asset, raw_storage, cfg)
        except PermanentJobError:
            _set_recording_fields(recording, {"status": "failed"})
            raise

        raw_suffix = _safe_raw_suffix(raw_asset.object_key)
        raw_path = work_dir / f"raw_input{raw_suffix}"
        raw_storage.get_to_file(raw_asset.object_key, raw_path)

        # Backfill raw asset size/sha256 if not yet populated
        if not raw_asset.sha256 or not raw_asset.size_bytes:
            raw_asset.sha256 = sha256_file(raw_path)
            raw_asset.size_bytes = raw_path.stat().st_size
            raw_asset.save(update_fields=["sha256", "size_bytes"])

        # 1. Probe and validate audio stream
        try:
            probe = probe_audio(raw_path)
        except InvalidAudioError as exc:
            _set_recording_fields(recording, {"status": "failed"})
            raise PermanentJobError(f"Invalid audio file: {exc}") from exc

        # 2. Reject silent or ultra-short spam audio
        is_valid_audio, max_vol_db = check_not_silent(raw_path)
        if not is_valid_audio:
            reason_msg = (
                f"Rejected silent or too-short audio upload "
                f"(duration={probe.duration_sec:.2f}s, max_volume={max_vol_db:.1f} dB)"
            )
            _set_recording_fields(recording, {"status": "failed"})
            _record_moderation_item(recording, reason="audio_spam", notes=reason_msg)
            raise PermanentJobError(reason_msg)

        # 3. Measure EBU R128 loudness & True Peak (measure ONLY — never compress!)
        lufs: float | None = None
        true_peak: float | None = None
        try:
            lufs, true_peak = measure_lufs(raw_path)
        except FFmpegError as exc:
            logger.warning("LUFS measurement failed for recording %s: %s", recording.pk, exc)

        # 4. Extract normalized 400-bar waveform peaks
        peaks = extract_waveform_peaks(raw_path, num_bars=400)

        # 5. Encode primary Opus WebM stream
        opus_path = work_dir / "stream.webm"
        encode_opus_webm(raw_path, opus_path, bitrate_kbps=opus_bitrate, threads=threads)
        opus_sha = sha256_file(opus_path)
        opus_key = f"recordings/{recording.pk}/stream.webm"
        opus_meta = hot_storage.put_file(
            opus_key,
            opus_path,
            content_type="audio/webm",
            cache_control=IMMUTABLE_CACHE_CONTROL,
        )
        MediaAsset.objects.update_or_create(
            recording=recording,
            role=MediaAsset.ROLE_STREAM_OPUS,
            deleted_at__isnull=True,
            defaults={
                "storage_tier": MediaAsset.TIER_HOT,
                "storage_backend": hot_storage.backend_name,
                "object_key": opus_key,
                "original_filename": f"{recording.pk}.webm",
                "mime_type": "audio/webm",
                "size_bytes": opus_meta.size_bytes,
                "sha256": opus_sha,
                "archive_verified": False,
            },
        )

        # 6. Encode optional AAC M4A fallback stream
        if enable_aac:
            aac_path = work_dir / "stream.m4a"
            encode_aac_m4a(raw_path, aac_path, bitrate_kbps=aac_bitrate, threads=threads)
            aac_sha = sha256_file(aac_path)
            aac_key = f"recordings/{recording.pk}/stream.m4a"
            aac_meta = hot_storage.put_file(
                aac_key,
                aac_path,
                content_type="audio/mp4",
                cache_control=IMMUTABLE_CACHE_CONTROL,
            )
            MediaAsset.objects.update_or_create(
                recording=recording,
                role=MediaAsset.ROLE_STREAM_AAC,
                deleted_at__isnull=True,
                defaults={
                    "storage_tier": MediaAsset.TIER_HOT,
                    "storage_backend": hot_storage.backend_name,
                    "object_key": aac_key,
                    "original_filename": f"{recording.pk}.m4a",
                    "mime_type": "audio/mp4",
                    "size_bytes": aac_meta.size_bytes,
                    "sha256": aac_sha,
                    "archive_verified": False,
                },
            )

        # 7. Verified lossless FLAC (or original lossy) Cold Archival
        # Defer raw hot-storage deletion until AFTER Step 8 persists recording status/metadata
        # so a transient DB error in Step 8 never destroys the raw file before retry.
        should_delete_raw = False
        if archive_flac:
            verified, detail = _archive_to_cold_storage(
                recording=recording,
                raw_asset=raw_asset,
                raw_path=raw_path,
                work_dir=work_dir,
                is_lossless=probe.is_lossless,
                threads=threads,
                delete_raw_after_archive=False,
            )
            if verified:
                should_delete_raw = delete_raw_after
            else:
                _enqueue_archive_retry(recording, raw_asset, detail)

        # 8. Update recording metadata and publish (or hold TL0 for moderation)
        uploader = _get_recording_uploader(recording)
        trust_level = int(getattr(uploader, "trust_level", 0) or 0) if uploader is not None else 0
        new_status = "pending_mod" if (trust_level == 0 and hold_tl0_for_mod) else "published"

        codec_info = {
            "codec": probe.codec_name,
            "sample_rate": probe.sample_rate,
            "channels": probe.channels,
            "bit_rate": probe.bit_rate,
            "is_lossless": probe.is_lossless,
            "max_volume_db": round(max_vol_db, 2),
        }
        _set_recording_fields(
            recording,
            {
                "duration_sec": round(probe.duration_sec, 2),
                "integrated_lufs": lufs,
                "true_peak_db": true_peak,
                "waveform_peaks": peaks,
                "audio_codec_info": codec_info,
                "status": new_status,
            },
        )

        # 8b. Now that recording status/metadata is safely persisted and cold archive is verified,
        # optionally delete the raw hot upload.
        if should_delete_raw:
            try:
                raw_storage.delete(raw_asset.object_key)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Failed to delete raw hot object %s after verified cold archive and publish",
                    raw_asset.object_key,
                )
            else:
                raw_asset.deleted_at = timezone.now()
                raw_asset.save(update_fields=["deleted_at"])

        # 9. Recalculate uploader storage usage
        recalculate_user_storage_bytes(uploader)

        # 10. Trigger post-publish hook (linked forum thread + search index)
        if new_status == "published":
            _call_on_recording_published(recording)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def process_archive_retry(job: TranscodeJob) -> None:
    """Retry pushing an unarchived raw upload to Cold Archive and verify before raw cleanup."""
    if job.recording is None:
        raise PermanentJobError(f"Archive retry job {job.id} has no associated recording")

    recording = job.recording
    cfg = get_site_config()
    delete_raw_after = _cfg_bool(cfg, "delete_raw_after_cold_archive", True)
    threads = max(1, int(getattr(settings, "TRANSCODE_FFMPEG_THREADS", 1)))

    raw_asset = _get_active_raw_asset(job)

    # Check if a verified archive already exists
    existing_verified = MediaAsset.objects.filter(
        recording=recording,
        role=MediaAsset.ROLE_ARCHIVE_FLAC,
        archive_verified=True,
        deleted_at__isnull=True,
    ).exists()
    if existing_verified:
        if delete_raw_after:
            raw_storage = _resolve_backend_for_asset(raw_asset)
            raw_storage.delete(raw_asset.object_key)
            raw_asset.deleted_at = timezone.now()
            raw_asset.save(update_fields=["deleted_at"])
            recalculate_user_storage_bytes(_get_recording_uploader(recording))
        return

    tmp_root = Path(getattr(settings, "TRANSCODE_TMP_DIR", Path("/tmp/virtual_pipe_organ_transcode")))
    work_dir = tmp_root / str(job.id)
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        raw_storage = _resolve_backend_for_asset(raw_asset)
        _enforce_raw_size_ceiling(raw_asset, raw_storage, cfg)
        raw_suffix = _safe_raw_suffix(raw_asset.object_key)
        raw_path = work_dir / f"raw_input{raw_suffix}"
        raw_storage.get_to_file(raw_asset.object_key, raw_path)

        probe = probe_audio(raw_path)
        verified, detail = _archive_to_cold_storage(
            recording=recording,
            raw_asset=raw_asset,
            raw_path=raw_path,
            work_dir=work_dir,
            is_lossless=probe.is_lossless,
            threads=threads,
            delete_raw_after_archive=delete_raw_after,
        )
        if not verified:
            raise StorageError(f"Cold archive retry verification failed: {detail}")

        recalculate_user_storage_bytes(_get_recording_uploader(recording))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def purge_expired_assets() -> int:
    """Physically delete all MediaAssets past ``purge_after`` and stamp ``deleted_at``."""
    now = timezone.now()
    due_assets = list(
        MediaAsset.objects.select_related("recording").filter(
            purge_after__lte=now,
            deleted_at__isnull=True,
        )
    )
    purged_count = 0
    affected_users: dict[Any, Any] = {}

    for asset in due_assets:
        backend = _resolve_backend_for_asset(asset)
        try:
            backend.delete(asset.object_key)
        except Exception:  # noqa: BLE001
            logger.exception(
                "Failed deleting expired asset %s (%s)",
                asset.id,
                asset.object_key,
            )
            continue

        asset.deleted_at = timezone.now()
        asset.save(update_fields=["deleted_at"])
        purged_count += 1

        uploader = _get_recording_uploader(asset.recording)
        if uploader is not None:
            affected_users[uploader.pk] = uploader

    for user in affected_users.values():
        recalculate_user_storage_bytes(user)

    return purged_count


def process_purge_assets(job: TranscodeJob) -> None:
    """Execute a JOB_PURGE job to physically delete expired soft-deleted MediaAssets."""
    purged = purge_expired_assets()
    payload = dict(job.payload) if isinstance(job.payload, dict) else {}
    payload["purged_count"] = purged
    job.payload = payload
    job.save(update_fields=["payload"])
    logger.info("Purge job %s deleted %d expired media asset(s)", job.id, purged)


def process_consistency_check(job: TranscodeJob) -> None:
    """Execute a JOB_CONSISTENCY_CHECK job via apps.core.consistency.run_consistency_check."""
    from apps.core.consistency import run_consistency_check
    from apps.core.models import ConsistencyCheckRun

    payload = dict(job.payload) if isinstance(job.payload, dict) else {}
    repair = bool(payload.get("repair", False))
    verify_checksums = bool(payload.get("verify_checksums", False))
    trigger = str(payload.get("trigger") or ConsistencyCheckRun.TRIGGER_WORKER)

    run_obj = None
    run_id_raw = payload.get("run_id")
    if run_id_raw:
        try:
            parsed_run_id = uuid.UUID(str(run_id_raw))
        except (ValueError, TypeError, AttributeError):
            logger.warning(
                "Ignoring malformed run_id %r in consistency_check job %s",
                run_id_raw,
                job.id,
            )
        else:
            run_obj = ConsistencyCheckRun.objects.filter(pk=parsed_run_id).first()

    triggered_by = run_obj.triggered_by if run_obj is not None else None
    run = run_consistency_check(
        run_obj=run_obj,
        repair=repair,
        verify_checksums=verify_checksums,
        trigger=trigger,
        triggered_by=triggered_by,
    )

    payload["run_id"] = str(run.id)
    payload["status"] = run.status
    payload["issues_found"] = run.issues_found
    payload["issues_repaired"] = run.issues_repaired
    job.payload = payload
    job.save(update_fields=["payload"])
    logger.info(
        "Consistency check job %s finished run %s (status=%s, issues=%d, repaired=%d)",
        job.id,
        run.id,
        run.status,
        run.issues_found,
        run.issues_repaired,
    )


def execute_job(job: TranscodeJob) -> None:
    """Dispatch and finalize a claimed TranscodeJob with retry/dead-letter handling."""
    try:
        if job.job_type == TranscodeJob.JOB_TRANSCODE:
            process_transcode_and_archive(job)
        elif job.job_type == TranscodeJob.JOB_ARCHIVE_RETRY:
            process_archive_retry(job)
        elif job.job_type == TranscodeJob.JOB_PURGE:
            process_purge_assets(job)
        elif job.job_type == TranscodeJob.JOB_CONSISTENCY_CHECK:
            process_consistency_check(job)
        else:
            raise PermanentJobError(f"Unknown job_type: {job.job_type!r}")
    except PermanentJobError as exc:
        logger.warning("Job %s failed permanently: %s", job.id, exc)
        now = timezone.now()
        prefix = f"{job.error_log}\n" if job.error_log else ""
        job.error_log = f"{prefix}[{now.isoformat()}] {exc}"
        job.status = TranscodeJob.STATUS_FAILED
        job.completed_at = now
        job.save(update_fields=["error_log", "status", "completed_at"])
    except Exception as exc:  # noqa: BLE001
        logger.exception("Job %s raised an error (attempt %d/%d)", job.id, job.attempts, job.max_attempts)
        now = timezone.now()
        tb = traceback.format_exc()
        prefix = f"{job.error_log}\n" if job.error_log else ""
        job.error_log = f"{prefix}[{now.isoformat()} attempt {job.attempts}] {exc}\n{tb}"

        if job.attempts >= job.max_attempts:
            job.status = TranscodeJob.STATUS_DEAD
            job.completed_at = now
            job.save(update_fields=["error_log", "status", "completed_at"])
            if (
                job.job_type == TranscodeJob.JOB_TRANSCODE
                and job.recording is not None
                and getattr(job.recording, "status", "") not in ("published", "pending_mod")
            ):
                _set_recording_fields(job.recording, {"status": "failed"})
        else:
            backoff_seconds = 30 * (2 ** max(0, job.attempts - 1))
            job.status = TranscodeJob.STATUS_QUEUED
            job.run_after = now + timedelta(seconds=backoff_seconds)
            job.locked_at = None
            job.worker_id = ""
            job.save(
                update_fields=[
                    "error_log",
                    "status",
                    "run_after",
                    "locked_at",
                    "worker_id",
                ]
            )
    else:
        job.status = TranscodeJob.STATUS_COMPLETED
        job.completed_at = timezone.now()
        job.save(update_fields=["status", "completed_at"])


def run_once(worker_id: str | None = None) -> bool:
    """Claim and process a single due job. Returns True if a job was processed."""
    close_old_connections()
    job = claim_next_job(worker_id=worker_id)
    if job is None:
        return False
    logger.info("Worker %s claimed job %s (%s)", job.worker_id, job.id, job.job_type)
    execute_job(job)
    return True


def run_forever(poll_interval: float = 2.0, worker_id: str | None = None) -> None:
    """Poll the durable job queue continuously until interrupted by SIGINT/SIGTERM."""
    wid = worker_id or _default_worker_id()
    stop_requested = False

    def _handle_stop(signum, frame):  # noqa: ANN001
        nonlocal stop_requested
        del signum, frame
        logger.info("Worker %s received stop signal; finishing current job...", wid)
        stop_requested = True

    try:
        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)
    except ValueError:
        # Not running in the main thread (e.g., tests)
        pass

    sweep_orphaned_transcode_dirs()
    reclaim_stale_running_jobs()
    logger.info("Media pipeline worker %s started (poll_interval=%.1fs)", wid, poll_interval)
    while not stop_requested:
        try:
            did_work = run_once(worker_id=wid)
        except Exception:  # noqa: BLE001
            logger.exception("Worker loop encountered unexpected error")
            did_work = False

        if not did_work and not stop_requested:
            time.sleep(max(0.2, float(poll_interval)))

    logger.info("Media pipeline worker %s stopped cleanly", wid)
