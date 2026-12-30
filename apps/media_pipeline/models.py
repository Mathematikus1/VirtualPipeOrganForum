"""Models for tracking external media assets and asynchronous transcode/archive jobs."""
from __future__ import annotations

import uuid

from django.db import models
from django.utils import timezone


class MediaAsset(models.Model):
    """Pointer to a binary media file stored outside the database."""

    ROLE_RAW = "raw_upload"
    ROLE_ARCHIVE_FLAC = "archive_flac"
    ROLE_STREAM_OPUS = "stream_opus"
    ROLE_STREAM_AAC = "stream_aac"
    ROLE_MIDI = "midi"
    ROLE_COVER = "cover"

    ROLE_CHOICES = [
        (ROLE_RAW, "Raw Upload"),
        (ROLE_ARCHIVE_FLAC, "Cold Archive Master (FLAC/Original)"),
        (ROLE_STREAM_OPUS, "Opus WebM Stream"),
        (ROLE_STREAM_AAC, "AAC M4A Fallback Stream"),
        (ROLE_MIDI, "MIDI Performance"),
        (ROLE_COVER, "Cover Artwork"),
    ]

    TIER_HOT = "hot"
    TIER_COLD = "cold_archive"

    TIER_CHOICES = [
        (TIER_HOT, "Hot Storage"),
        (TIER_COLD, "Cold Archive"),
    ]

    BACKEND_LOCAL = "local"
    BACKEND_S3 = "s3"
    BACKEND_SFTP = "sftp"

    BACKEND_CHOICES = [
        (BACKEND_LOCAL, "Local Filesystem"),
        (BACKEND_S3, "S3-Compatible Object Storage"),
        (BACKEND_SFTP, "SFTP Cold Storage"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recording = models.ForeignKey(
        "recordings.Recording",
        on_delete=models.CASCADE,
        related_name="media_assets",
    )
    role = models.CharField(max_length=32, choices=ROLE_CHOICES, db_index=True)
    storage_tier = models.CharField(
        max_length=32,
        choices=TIER_CHOICES,
        default=TIER_HOT,
    )
    storage_backend = models.CharField(
        max_length=16,
        choices=BACKEND_CHOICES,
        default=BACKEND_LOCAL,
    )
    object_key = models.CharField(max_length=512, db_index=True)
    original_filename = models.CharField(max_length=255, blank=True)
    mime_type = models.CharField(max_length=128, blank=True)
    size_bytes = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)
    archive_verified = models.BooleanField(default=False)
    purge_after = models.DateTimeField(null=True, blank=True, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["recording", "role"]),
            models.Index(fields=["purge_after", "deleted_at"]),
        ]

    def __str__(self) -> str:
        state = "deleted" if self.deleted_at else self.storage_tier
        return f"{self.role} ({state}:{self.storage_backend}) — {self.object_key}"

    @property
    def is_active(self) -> bool:
        return self.deleted_at is None

    def get_playback_url(
        self,
        ttl: int = 3600,
        download_filename: str | None = None,
    ) -> str:
        """Return a hot-storage playback or download URL for this asset."""
        from apps.media_pipeline.storage import get_hot_storage

        return get_hot_storage().get_playback_url(
            self.object_key,
            ttl=ttl,
            download_filename=download_filename,
        )


class TranscodeJob(models.Model):
    """Database-backed durable job queue for transcoding, cold archival, and asset purges."""

    JOB_TRANSCODE = "transcode_and_archive"
    JOB_ARCHIVE_RETRY = "archive_retry"
    JOB_PURGE = "purge_assets"
    JOB_CONSISTENCY_CHECK = "consistency_check"

    JOB_TYPE_CHOICES = [
        (JOB_TRANSCODE, "Transcode & Cold Archive"),
        (JOB_ARCHIVE_RETRY, "Cold Archive Retry"),
        (JOB_PURGE, "Purge Expired Assets"),
        (JOB_CONSISTENCY_CHECK, "System Consistency Check"),
    ]

    STATUS_QUEUED = "queued"
    STATUS_RUNNING = "running"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    STATUS_DEAD = "dead"

    STATUS_CHOICES = [
        (STATUS_QUEUED, "Queued"),
        (STATUS_RUNNING, "Running"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_FAILED, "Failed"),
        (STATUS_DEAD, "Dead"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recording = models.ForeignKey(
        "recordings.Recording",
        on_delete=models.CASCADE,
        related_name="transcode_jobs",
        null=True,
        blank=True,
    )
    job_type = models.CharField(
        max_length=32,
        choices=JOB_TYPE_CHOICES,
        default=JOB_TRANSCODE,
        db_index=True,
    )
    PRIORITY_NORMAL = 0
    PRIORITY_BULK_IMPORT = 10

    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_QUEUED,
        db_index=True,
    )
    priority = models.SmallIntegerField(default=PRIORITY_NORMAL, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=3)
    payload = models.JSONField(default=dict, blank=True)
    error_log = models.TextField(blank=True)
    worker_id = models.CharField(max_length=128, blank=True)
    run_after = models.DateTimeField(default=timezone.now, db_index=True)
    locked_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "priority", "run_after"]),
        ]

    def __str__(self) -> str:
        rec_label = str(self.recording_id) if self.recording_id else "global"
        return f"{self.job_type} [{self.status}] ({rec_label})"
