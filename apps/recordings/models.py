"""Domain models for organ recordings, recitals, playlists, and verified play events."""
from __future__ import annotations

import json
import logging
import math
import re
import uuid
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from apps.media_pipeline.storage import InvalidKeyError, StorageError

logger = logging.getLogger(__name__)

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }
)


def extract_youtube_video_id(url: str | None) -> str:
    """Safely extract an 11-character YouTube video ID from standard YouTube URLs."""
    if not url or not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower()
    if host not in _YOUTUBE_HOSTS:
        return ""

    candidate = ""
    path_parts = [part for part in (parsed.path or "").split("/") if part]
    if host in ("youtu.be", "www.youtu.be"):
        candidate = path_parts[0] if path_parts else ""
    else:
        query_v = parse_qs(parsed.query).get("v", [])
        if query_v:
            candidate = query_v[0]
        elif len(path_parts) >= 2 and path_parts[0] in ("embed", "shorts", "live", "v"):
            candidate = path_parts[1]

    candidate = candidate.strip()
    if _YOUTUBE_ID_RE.match(candidate):
        return candidate
    return ""


class Recording(models.Model):
    """A virtual pipe organ recording published to the Concert Hall."""

    ACOUSTICS_DRY = "dry"
    ACOUSTICS_SEMI_DRY = "semi_dry"
    ACOUSTICS_WET = "wet"
    ACOUSTICS_SURROUND = "surround"

    ACOUSTICS_CHOICES = [
        (ACOUSTICS_DRY, _("Dry")),
        (ACOUSTICS_SEMI_DRY, _("Semi-Dry")),
        (ACOUSTICS_WET, _("Wet")),
        (ACOUSTICS_SURROUND, _("Surround")),
    ]

    LICENSE_ALL_RIGHTS = "all_rights_reserved"
    LICENSE_CC_BY = "cc_by"
    LICENSE_CC_BY_NC = "cc_by_nc"
    LICENSE_CC_BY_SA = "cc_by_sa"
    LICENSE_CC0 = "cc0"

    LICENSE_CHOICES = [
        (LICENSE_ALL_RIGHTS, _("All Rights Reserved (Personal Listening)")),
        (LICENSE_CC_BY, _("CC BY 4.0")),
        (LICENSE_CC_BY_NC, _("CC BY-NC 4.0")),
        (LICENSE_CC_BY_SA, _("CC BY-SA 4.0")),
        (LICENSE_CC0, _("CC0 Public Domain")),
    ]

    STATUS_UPLOADING = "uploading"
    STATUS_PROCESSING = "processing"
    STATUS_PENDING_MOD = "pending_mod"
    STATUS_PUBLISHED = "published"
    STATUS_FAILED = "failed"
    STATUS_DELETED = "deleted"

    STATUS_CHOICES = [
        (STATUS_UPLOADING, _("Uploading")),
        (STATUS_PROCESSING, _("Processing")),
        (STATUS_PENDING_MOD, _("Pending Moderation")),
        (STATUS_PUBLISHED, _("Published")),
        (STATUS_FAILED, _("Failed")),
        (STATUS_DELETED, _("Deleted")),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    uploader = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recordings",
    )
    title = models.CharField(max_length=250)
    slug = models.SlugField(max_length=260, blank=True, db_index=True)

    composer = models.ForeignKey(
        "catalog.Composer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recordings",
    )
    composer_freetext = models.CharField(max_length=200, blank=True)
    catalogue_number = models.CharField(
        max_length=80,
        blank=True,
        help_text="e.g. BWV 565, Op. 42 No. 5",
    )

    period_genre = models.ForeignKey(
        "catalog.PeriodGenre",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recordings",
    )
    period_genre_freetext = models.CharField(max_length=120, blank=True)

    liturgical_season = models.ForeignKey(
        "catalog.LiturgicalSeason",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recordings",
    )
    liturgical_season_freetext = models.CharField(max_length=120, blank=True)

    vpo_software = models.ForeignKey(
        "catalog.VPOSoftware",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recordings",
    )
    vpo_software_version = models.CharField(max_length=60, blank=True)

    sample_sets = models.ManyToManyField(
        "catalog.SampleSet",
        blank=True,
        related_name="recordings",
    )

    acoustics = models.CharField(max_length=20, blank=True, choices=ACOUSTICS_CHOICES)
    is_live_performance = models.BooleanField(
        default=True,
        help_text="Live played vs. MIDI-rendered",
    )
    registration_notes = models.TextField(blank=True)
    description = models.TextField(blank=True)
    tags = models.CharField(
        max_length=300,
        blank=True,
        help_text="Comma-separated tags",
    )
    score_url = models.URLField(
        blank=True,
        help_text="External score link e.g. IMSLP",
    )
    youtube_url = models.URLField(blank=True)

    allow_download = models.BooleanField(default=True)
    license = models.CharField(
        max_length=30,
        default=LICENSE_ALL_RIGHTS,
        choices=LICENSE_CHOICES,
    )
    rights_confirmed = models.BooleanField(default=False)

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_UPLOADING,
        db_index=True,
    )

    # Audio metadata populated asynchronously by apps.media_pipeline.worker
    duration_sec = models.PositiveIntegerField(default=0)
    integrated_lufs = models.FloatField(null=True, blank=True)
    true_peak_db = models.FloatField(null=True, blank=True)
    waveform_peaks = models.JSONField(default=list, blank=True)
    audio_codec_info = models.JSONField(default=dict, blank=True)

    # Denormalized counters
    play_count = models.PositiveIntegerField(default=0, db_index=True)
    reaction_count = models.PositiveIntegerField(default=0, db_index=True)
    comment_count = models.PositiveIntegerField(default=0)

    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)

    # Legacy import deduplication & deferred discussion flag
    external_source = models.CharField(max_length=60, blank=True, default="", db_index=True)
    external_source_id = models.CharField(max_length=120, blank=True, default="", db_index=True)
    suppress_auto_forum_topic = models.BooleanField(default=False)

    class Meta:
        ordering = ["-published_at", "-created_at"]
        indexes = [
            models.Index(fields=["status", "deleted_at", "-published_at"]),
            models.Index(fields=["status", "-play_count"]),
            models.Index(fields=["status", "-reaction_count"]),
            models.Index(fields=["uploader", "status"]),
            models.Index(fields=["uploader", "external_source", "external_source_id"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["uploader", "external_source", "external_source_id"],
                condition=~models.Q(external_source="") & ~models.Q(external_source_id=""),
                name="uniq_recording_uploader_external_source",
            ),
        ]

    def __str__(self) -> str:
        composer = self.composer_display
        if composer:
            return f"{self.title} — {composer}"
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title or "")[:250]
            self.slug = base or str(self.id)[:12]
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        return reverse("recordings:detail", kwargs={"pk": self.pk})

    def _get_active_asset(self, role: str):
        """Fetch an active MediaAsset by role, honoring prefetch_related caches."""
        prefetched = getattr(self, "_prefetched_objects_cache", None)
        if prefetched and "media_assets" in prefetched:
            for asset in prefetched["media_assets"]:
                if asset.role == role and asset.deleted_at is None:
                    return asset
            return None
        return (
            self.media_assets.filter(role=role, deleted_at__isnull=True)
            .order_by("-created_at")
            .first()
        )

    @property
    def composer_display(self) -> str:
        if self.composer_id and self.composer is not None:
            return str(self.composer)
        return (self.composer_freetext or "").strip()

    @property
    def period_display(self) -> str:
        if self.period_genre_id and self.period_genre is not None:
            return str(self.period_genre)
        return (self.period_genre_freetext or "").strip()

    @property
    def season_display(self) -> str:
        if self.liturgical_season_id and self.liturgical_season is not None:
            return str(self.liturgical_season)
        return (self.liturgical_season_freetext or "").strip()

    @property
    def organ_display(self) -> str:
        prefetched = getattr(self, "_prefetched_objects_cache", None)
        if prefetched and "sample_sets" in prefetched:
            sets = prefetched["sample_sets"]
        elif self.pk:
            sets = list(self.sample_sets.all())
        else:
            sets = []
        return ", ".join(str(s) for s in sets)

    @property
    def tag_list(self) -> list[str]:
        return [t.strip() for t in (self.tags or "").split(",") if t.strip()]

    @property
    def youtube_embed_id(self) -> str:
        return extract_youtube_video_id(self.youtube_url)

    def _safe_asset_playback_url(self, asset, *, download_filename: str | None = None) -> str:
        if asset is None:
            return ""
        try:
            if download_filename is not None:
                return asset.get_playback_url(download_filename=download_filename)
            return asset.get_playback_url()
        except (StorageError, InvalidKeyError, ValueError, OSError):
            logger.warning(
                "Failed resolving playback URL for recording %s asset %s",
                self.pk,
                getattr(asset, "pk", "?"),
                exc_info=True,
            )
            return ""

    @staticmethod
    def _safe_finite_float(val) -> float | None:
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            return float(val)
        return None

    @property
    def safe_integrated_lufs(self) -> float | None:
        return self._safe_finite_float(self.integrated_lufs)

    @property
    def safe_true_peak_db(self) -> float | None:
        return self._safe_finite_float(self.true_peak_db)

    @property
    def safe_waveform_peaks(self) -> list[float]:
        peaks = self.waveform_peaks
        if not isinstance(peaks, list):
            return []
        return [
            round(max(0.0, min(1.0, float(p))), 4)
            for p in peaks
            if isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(p)
        ]

    @property
    def primary_stream_url(self) -> str:
        opus = self._get_active_asset("stream_opus")
        if opus is not None:
            url = self._safe_asset_playback_url(opus)
            if url:
                return url
        aac = self._get_active_asset("stream_aac")
        if aac is not None:
            return self._safe_asset_playback_url(aac)
        return ""

    @property
    def fallback_stream_url(self) -> str:
        opus = self._get_active_asset("stream_opus")
        aac = self._get_active_asset("stream_aac")
        if opus is not None and aac is not None:
            return self._safe_asset_playback_url(aac)
        return ""

    @property
    def download_url(self) -> str:
        if not self.allow_download:
            return ""
        opus = self._get_active_asset("stream_opus")
        if opus is not None:
            filename = f"{self.slug or self.pk}.webm"
            url = self._safe_asset_playback_url(opus, download_filename=filename)
            if url:
                return url
        aac = self._get_active_asset("stream_aac")
        if aac is not None:
            filename = f"{self.slug or self.pk}.m4a"
            return self._safe_asset_playback_url(aac, download_filename=filename)
        return ""

    @property
    def midi_download_url(self) -> str:
        midi = self._get_active_asset("midi")
        if midi is None:
            return ""
        filename = f"{self.slug or self.pk}.mid"
        return self._safe_asset_playback_url(midi, download_filename=filename)

    @property
    def cover_url(self) -> str:
        cover = self._get_active_asset("cover")
        if cover is None:
            return ""
        return self._safe_asset_playback_url(cover)

    @property
    def is_archive_verified(self) -> bool:
        prefetched = getattr(self, "_prefetched_objects_cache", None)
        if prefetched and "media_assets" in prefetched:
            return any(
                asset.role == "archive_flac"
                and asset.deleted_at is None
                and bool(asset.archive_verified)
                for asset in prefetched["media_assets"]
            )
        return self.media_assets.filter(
            role="archive_flac",
            archive_verified=True,
            deleted_at__isnull=True,
        ).exists()

    @property
    def codec_summary(self) -> str:
        info = self.audio_codec_info
        if not isinstance(info, dict) or not info:
            return ""
        parts: list[str] = []
        codec = str(info.get("codec") or "").upper()
        if codec:
            parts.append(codec)
        sr = info.get("sample_rate")
        if sr and not isinstance(sr, bool):
            try:
                sr_val = float(sr)
                if math.isfinite(sr_val) and sr_val > 0:
                    parts.append(f"{sr_val / 1000:.1f} kHz")
            except (TypeError, ValueError, OverflowError):
                pass
        ch = info.get("channels")
        if ch and not isinstance(ch, bool):
            try:
                ch_val = float(ch)
                if math.isfinite(ch_val) and ch_val > 0:
                    ch_int = int(ch_val)
                    parts.append("Stereo" if ch_int == 2 else f"{ch_int}ch")
            except (TypeError, ValueError, OverflowError):
                pass
        return " · ".join(parts)

    @property
    def player_payload(self) -> dict:
        """Exact payload dictionary expected by static/js/player.js extractTrackFromElement()."""
        payload = {
            "id": str(self.pk),
            "title": self.title,
            "composer": self.composer_display,
            "organ": self.organ_display,
            "url": self.primary_stream_url,
            "fallbackUrl": self.fallback_stream_url,
            "downloadUrl": self.download_url,
            "allowDownload": bool(self.allow_download),
            "lufs": self.safe_integrated_lufs,
            "peaks": self.safe_waveform_peaks,
            "detailUrl": self.get_absolute_url(),
        }
        true_peak = self.safe_true_peak_db
        if true_peak is not None:
            payload["truePeakDb"] = true_peak
        return payload

    @property
    def player_payload_json(self) -> str:
        """Compact JSON string for data-track-json on [data-play-track] buttons."""
        return json.dumps(self.player_payload, separators=(",", ":"), allow_nan=False)


class Recital(models.Model):
    """Multi-movement organ recital or album curated by a musician."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    curator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recitals",
    )
    title = models.CharField(max_length=250)
    description = models.TextField(blank=True)
    is_public = models.BooleanField(default=True, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.title

    def get_absolute_url(self) -> str:
        return reverse("recordings:recital_detail", kwargs={"pk": self.pk})


class RecitalItem(models.Model):
    """An ordered movement or track inside a Recital."""

    recital = models.ForeignKey(
        Recital,
        on_delete=models.CASCADE,
        related_name="items",
    )
    recording = models.ForeignKey(
        Recording,
        on_delete=models.CASCADE,
        related_name="recital_items",
    )
    position = models.PositiveSmallIntegerField(default=1)
    movement_label = models.CharField(max_length=160, blank=True)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self) -> str:
        label = self.movement_label or self.recording.title
        return f"{self.recital.title} #{self.position}: {label}"


class Playlist(models.Model):
    """User-curated listening playlist of recordings."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="playlists",
    )
    title = models.CharField(max_length=250)
    description = models.TextField(blank=True)
    is_public = models.BooleanField(default=True, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    external_source = models.CharField(max_length=60, blank=True, default="", db_index=True)
    external_source_id = models.CharField(max_length=120, blank=True, default="", db_index=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "external_source", "external_source_id"],
                condition=~models.Q(external_source="") & ~models.Q(external_source_id=""),
                name="uniq_playlist_owner_external_source",
            ),
        ]

    def __str__(self) -> str:
        return self.title

    def get_absolute_url(self) -> str:
        return reverse("recordings:playlist_detail", kwargs={"pk": self.pk})


class PlaylistItem(models.Model):
    """An ordered recording entry in a Playlist."""

    playlist = models.ForeignKey(
        Playlist,
        on_delete=models.CASCADE,
        related_name="items",
    )
    recording = models.ForeignKey(
        Recording,
        on_delete=models.CASCADE,
        related_name="playlist_items",
    )
    position = models.PositiveSmallIntegerField(default=1)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "added_at"]

    def __str__(self) -> str:
        return f"{self.playlist.title} #{self.position}: {self.recording.title}"


class PlayEvent(models.Model):
    """Deduplicated listening play event recorded after >=30s of playback."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recording = models.ForeignKey(
        Recording,
        on_delete=models.CASCADE,
        related_name="play_events",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="play_events",
    )
    ip_hash = models.CharField(max_length=64, db_index=True)
    session_key = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["recording", "created_at"]),
            models.Index(fields=["recording", "ip_hash", "created_at"]),
            models.Index(fields=["recording", "user", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"PlayEvent({self.recording_id} @ {self.created_at:%Y-%m-%d %H:%M})"
