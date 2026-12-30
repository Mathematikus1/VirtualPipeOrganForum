"""Django Unfold admin registration for MediaAsset and TranscodeJob."""
from __future__ import annotations

from django.contrib import admin, messages
from django.utils import timezone
from unfold.admin import ModelAdmin

from apps.media_pipeline.models import MediaAsset, TranscodeJob
from apps.media_pipeline.worker import purge_expired_assets


@admin.action(description="Purge Expired Assets Now")
def purge_expired_assets_now(modeladmin, request, queryset) -> None:
    del modeladmin, queryset
    count = purge_expired_assets()
    messages.success(
        request,
        f"Purged {count} expired media asset(s) from external storage.",
    )


@admin.action(description="Retry Failed Jobs")
def retry_failed_jobs(modeladmin, request, queryset) -> None:
    del modeladmin
    eligible = queryset.filter(
        status__in=[TranscodeJob.STATUS_FAILED, TranscodeJob.STATUS_DEAD]
    )
    updated = eligible.update(
        status=TranscodeJob.STATUS_QUEUED,
        attempts=0,
        run_after=timezone.now(),
        locked_at=None,
        completed_at=None,
        worker_id="",
    )
    messages.success(
        request,
        f"Re-queued {updated} failed/dead transcode job(s).",
    )


@admin.register(MediaAsset)
class MediaAssetAdmin(ModelAdmin):
    list_display = (
        "id",
        "recording",
        "role",
        "storage_tier",
        "storage_backend",
        "size_bytes",
        "archive_verified",
        "purge_after",
        "deleted_at",
        "created_at",
    )
    list_filter = (
        "role",
        "storage_tier",
        "storage_backend",
        "archive_verified",
    )
    search_fields = (
        "object_key",
        "original_filename",
        "sha256",
        "recording__id",
    )
    readonly_fields = ("id", "created_at")
    ordering = ("-created_at",)
    actions = (purge_expired_assets_now,)


@admin.register(TranscodeJob)
class TranscodeJobAdmin(ModelAdmin):
    list_display = (
        "id",
        "job_type",
        "status",
        "recording",
        "attempts",
        "max_attempts",
        "worker_id",
        "run_after",
        "completed_at",
        "created_at",
    )
    list_filter = (
        "job_type",
        "status",
    )
    search_fields = (
        "id",
        "worker_id",
        "recording__id",
        "error_log",
    )
    readonly_fields = ("id", "created_at", "locked_at", "completed_at")
    ordering = ("-created_at",)
    actions = (retry_failed_jobs, purge_expired_assets_now)
