"""Views for Concert Hall, Search, Charts, Direct-to-Storage Upload Studio, Detail, Recitals, and Playlists."""
from __future__ import annotations

import json
import logging
import mimetypes
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from django.apps import apps
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Count, F, Max, Q
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.core.antispam import (
    check_rate_limit,
    get_client_ip,
    validate_honeypot_and_timing,
    verify_captcha,
)
from apps.core.context_processors import user_is_moderator
from apps.core.image_utils import validate_and_sanitize_image
from apps.core.models import AuditLog, ModerationItem, SiteConfig
from apps.media_pipeline.models import MediaAsset, TranscodeJob
from apps.media_pipeline.storage import (
    InvalidKeyError,
    StorageError,
    UploadTooLargeError,
    get_hot_storage,
    sanitize_object_key,
)
from apps.recordings.forms import PlaylistForm, RecitalForm, RecordingEditForm
from apps.recordings.models import (
    Playlist,
    PlaylistItem,
    Recital,
    RecitalItem,
    Recording,
)
from apps.recordings.services import (
    SearchService,
    record_verified_play,
    soft_delete_recording,
    sync_recording_search_index,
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
ALLOWED_MIDI_EXTENSIONS = frozenset({".mid", ".midi"})
ALLOWED_COVER_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
MAX_MIDI_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_COVER_BYTES = 10 * 1024 * 1024  # 10 MiB

AUDIO_EXTENSION_MIME_TYPES: dict[str, str] = {
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".webm": "audio/webm",
    ".wma": "audio/x-ms-wma",
    ".wv": "audio/x-wavpack",
}

IMAGE_MIME_TO_EXTENSION: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


def _audio_mime_for_extension(ext: str) -> str:
    """Derive a safe server-side audio MIME type strictly from a validated extension."""
    clean_ext = (ext or "").lower()
    if clean_ext in AUDIO_EXTENSION_MIME_TYPES:
        return AUDIO_EXTENSION_MIME_TYPES[clean_ext]
    guessed = mimetypes.guess_type(f"file{clean_ext}")[0]
    if guessed and guessed.startswith("audio/"):
        return guessed
    return "application/octet-stream"


def _is_valid_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _sanitize_job_error_for_user(error_log: str) -> str:
    """Return a safe, path- and traceback-free error summary for non-staff owners."""
    text = (error_log or "").lower()
    if not text:
        return ""
    if "silent" in text or "silence" in text:
        return str(_("The uploaded audio appears to be silent or below the minimum audible level."))
    if "duration" in text or "too short" in text or "too long" in text:
        return str(_("The uploaded audio duration is outside the supported range."))
    if "size" in text or "ceiling" in text or "too large" in text or "quota" in text:
        return str(_("The uploaded audio file exceeds the allowed size limit."))
    if (
        "invalid audio" in text
        or "no audio stream" in text
        or "ffprobe" in text
        or "codec" in text
        or "corrupt" in text
    ):
        return str(
            _("The uploaded file could not be decoded as a valid audio recording. Please re-export and try again.")
        )
    if "storage" in text or "s3" in text or "connection" in text or "timeout" in text:
        return str(_("A temporary processing or storage error occurred. Please try uploading again later."))
    return str(_("The uploaded file could not be processed as valid audio. Please verify the file and try uploading again."))


def _get_model_safe(app_label: str, model_name: str):
    try:
        return apps.get_model(app_label, model_name)
    except LookupError:
        return None


def _safe_next_url(request: HttpRequest, fallback: str) -> str:
    candidate = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if candidate and url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return fallback


def _is_valid_http_url(url: str) -> bool:
    if not url:
        return True
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _load_catalog_options() -> dict[str, Any]:
    """Safely fetch catalog choices for search facets and the upload form."""
    options: dict[str, Any] = {
        "composers": [],
        "sample_sets": [],
        "producers": [],
        "organ_builders": [],
        "vpo_softwares": [],
        "periods": [],
        "seasons": [],
    }
    try:
        Composer = _get_model_safe("catalog", "Composer")
        if Composer is not None:
            options["composers"] = list(Composer.objects.all()[:500])

        SampleSet = _get_model_safe("catalog", "SampleSet")
        if SampleSet is not None:
            ss_qs = SampleSet.objects.filter(deleted_at__isnull=True, is_pending_mod=False)
            options["sample_sets"] = list(ss_qs.order_by("name")[:500])
            options["producers"] = list(
                ss_qs.exclude(producer="")
                .values_list("producer", flat=True)
                .distinct()
                .order_by("producer")[:200]
            )
            options["organ_builders"] = list(
                ss_qs.exclude(organ_builder="")
                .values_list("organ_builder", flat=True)
                .distinct()
                .order_by("organ_builder")[:200]
            )

        VPOSoftware = _get_model_safe("catalog", "VPOSoftware")
        if VPOSoftware is not None:
            options["vpo_softwares"] = list(VPOSoftware.objects.all()[:100])

        PeriodGenre = _get_model_safe("catalog", "PeriodGenre")
        if PeriodGenre is not None:
            options["periods"] = list(PeriodGenre.objects.all()[:100])

        LiturgicalSeason = _get_model_safe("catalog", "LiturgicalSeason")
        if LiturgicalSeason is not None:
            options["seasons"] = list(LiturgicalSeason.objects.all()[:100])
    except DatabaseError:
        logger.debug("Catalog tables not yet ready; returning empty options")
    return options


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _parse_request_data(request: HttpRequest) -> dict[str, Any]:
    """Read POST data from either JSON or standard form/multipart body."""
    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
            return body if isinstance(body, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}
    return request.POST.dict()


def _extract_sample_set_ids(request: HttpRequest, data: dict[str, Any]) -> list[str]:
    """Extract 0..N sample set IDs from JSON list or multipart getlist()."""
    if "application/json" in (request.content_type or "").lower():
        raw = data.get("sample_sets")
        if isinstance(raw, list):
            return [str(item).strip() for item in raw if str(item).strip()]
        if isinstance(raw, str) and raw.strip():
            return [s.strip() for s in raw.split(",") if s.strip()]
        return []
    raw_list = request.POST.getlist("sample_sets")
    result: list[str] = []
    for item in raw_list:
        for piece in str(item).split(","):
            piece = piece.strip()
            if piece:
                result.append(piece)
    return result


# =============================================================================
# Concert Hall Home, Faceted Search & Charts
# =============================================================================


@require_GET
def home(request: HttpRequest) -> HttpResponse:
    """Concert Hall homepage: Hero, latest recordings, top sample sets, and forum activity."""
    latest_recordings = list(SearchService.base_queryset()[:12])

    top_sample_sets = []
    SampleSet = _get_model_safe("catalog", "SampleSet")
    if SampleSet is not None:
        try:
            top_sample_sets = list(
                SampleSet.objects.filter(deleted_at__isnull=True, is_pending_mod=False)
                .annotate(
                    published_recording_count=Count(
                        "recordings",
                        filter=Q(
                            recordings__status=Recording.STATUS_PUBLISHED,
                            recordings__deleted_at__isnull=True,
                        ),
                    )
                )
                .prefetch_related("photos")
                .order_by("-published_recording_count", "-reaction_count", "name")[:6]
            )
        except DatabaseError:
            top_sample_sets = []

    recent_topics = []
    ForumTopic = _get_model_safe("forum", "ForumTopic")
    if ForumTopic is not None:
        try:
            recent_topics = list(
                ForumTopic.objects.filter(deleted_at__isnull=True)
                .select_related("category", "author", "recording")
                .order_by("-last_post_at")[:6]
            )
        except DatabaseError:
            recent_topics = []

    stats = {
        "recordings": Recording.objects.filter(
            status=Recording.STATUS_PUBLISHED, deleted_at__isnull=True
        ).count(),
        "recitals": Recital.objects.filter(is_public=True, deleted_at__isnull=True).count(),
        "playlists": Playlist.objects.filter(is_public=True, deleted_at__isnull=True).count(),
        "sample_sets": (
            SampleSet.objects.filter(deleted_at__isnull=True, is_pending_mod=False).count()
            if SampleSet is not None
            else 0
        ),
    }

    return render(
        request,
        "recordings/home.html",
        {
            "latest_recordings": latest_recordings,
            "top_sample_sets": top_sample_sets,
            "recent_topics": recent_topics,
            "stats": stats,
        },
    )


@require_GET
def search(request: HttpRequest) -> HttpResponse:
    """Full-text & rich faceted search UI across all published recordings."""
    results_qs = SearchService.search(request.GET)
    paginator = Paginator(results_qs, 24)
    page_obj = paginator.get_page(request.GET.get("page"))

    catalog_options = _load_catalog_options()
    active_filters: dict[str, str] = {}
    filter_keys = (
        "q",
        "composer",
        "sample_set",
        "producer",
        "organ_builder",
        "vpo_software",
        "acoustics",
        "period_genre",
        "liturgical_season",
        "has_midi",
        "allow_download",
        "uploader",
        "tag",
        "min_duration",
        "max_duration",
        "sort",
    )
    for key in filter_keys:
        val = (request.GET.get(key) or "").strip()
        if val:
            active_filters[key] = val

    # Preserve query params for pagination links (excluding page)
    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)
    pagination_qs = pagination_params.urlencode()

    sort_label_map = {
        "newest": _("Newest First"),
        "relevance": _("Best Match"),
        "most_played": _("Most Played"),
        "most_reacted": _("Most Reacted"),
        "most_discussed": _("Most Discussed"),
        "duration_asc": _("Shortest First"),
        "duration_desc": _("Longest First"),
    }
    sort_options = [
        (code, sort_label_map.get(code, label)) for code, label in SearchService.SORT_OPTIONS
    ]

    return render(
        request,
        "recordings/search.html",
        {
            "page_obj": page_obj,
            "total_results": paginator.count,
            "active_filters": active_filters,
            "pagination_qs": pagination_qs,
            "acoustics_choices": Recording.ACOUSTICS_CHOICES,
            "sort_options": sort_options,
            "selected_sort": active_filters.get("sort")
            or ("relevance" if active_filters.get("q") else "newest"),
            **catalog_options,
        },
    )


def _attach_bar_percent(items: list[tuple[Recording, int]]) -> list[dict[str, Any]]:
    max_val = max((metric for _, metric in items), default=0)
    rows: list[dict[str, Any]] = []
    for idx, (rec, metric) in enumerate(items, start=1):
        pct = int(round((metric / max_val) * 100)) if max_val > 0 else 0
        rows.append(
            {
                "rank": idx,
                "recording": rec,
                "metric": metric,
                "percent": max(pct, 6) if metric > 0 else 0,
            }
        )
    return rows


@require_GET
def charts(request: HttpRequest) -> HttpResponse:
    """Monthly (last 30 days) & All-Time Charts: Most Played, Most Reacted, Most Discussed."""
    period = (request.GET.get("period") or "month").strip().lower()
    if period not in ("month", "all"):
        period = "month"

    base_qs = SearchService.base_queryset()
    cutoff = timezone.now() - timedelta(days=30)

    if period == "all":
        most_played_raw = [
            (r, int(r.play_count or 0))
            for r in base_qs.order_by("-play_count", "-published_at")[:15]
        ]
        most_reacted_raw = [
            (r, int(r.reaction_count or 0))
            for r in base_qs.order_by("-reaction_count", "-published_at")[:15]
        ]
        most_discussed_raw = [
            (r, int(r.comment_count or 0))
            for r in base_qs.order_by("-comment_count", "-published_at")[:15]
        ]
    else:
        # Monthly Most Played: count PlayEvents in last 30 days (with fallback to recent recordings)
        played_qs = list(
            base_qs.annotate(
                recent_plays=Count(
                    "play_events",
                    filter=Q(play_events__created_at__gte=cutoff),
                )
            )
            .filter(recent_plays__gt=0)
            .order_by("-recent_plays", "-play_count", "-published_at")[:15]
        )
        if played_qs:
            most_played_raw = [(r, int(r.recent_plays)) for r in played_qs]
        else:
            most_played_raw = [
                (r, int(r.play_count or 0))
                for r in base_qs.filter(
                    Q(published_at__gte=cutoff) | Q(created_at__gte=cutoff)
                ).order_by("-play_count", "-published_at")[:15]
            ]

        # Monthly Most Reacted: count Reactions in last 30 days if available
        most_reacted_raw = []
        Reaction = _get_model_safe("interactions", "Reaction")
        if Reaction is not None:
            try:
                counts_map: dict[str, int] = {}
                for row in (
                    Reaction.objects.filter(
                        target_type="recording",
                        created_at__gte=cutoff,
                    )
                    .values("target_id")
                    .annotate(total=Count("id"))
                    .order_by("-total")[:25]
                ):
                    raw_tid = str(row["target_id"] or "").strip()
                    if _is_valid_uuid(raw_tid):
                        counts_map[raw_tid] = int(row["total"])
                if counts_map:
                    recs_by_id = {
                        str(r.pk): r for r in base_qs.filter(pk__in=list(counts_map.keys()))
                    }
                    ordered = [
                        (recs_by_id[rid], cnt)
                        for rid, cnt in sorted(counts_map.items(), key=lambda x: -x[1])
                        if rid in recs_by_id
                    ][:15]
                    most_reacted_raw = ordered
            except (DatabaseError, ValidationError):
                most_reacted_raw = []

        if not most_reacted_raw:
            most_reacted_raw = [
                (r, int(r.reaction_count or 0))
                for r in base_qs.filter(
                    Q(published_at__gte=cutoff) | Q(created_at__gte=cutoff)
                ).order_by("-reaction_count", "-published_at")[:15]
            ]

        # Monthly Most Discussed: count ForumPosts in last 30 days if available
        most_discussed_raw = []
        ForumPost = _get_model_safe("forum", "ForumPost")
        if ForumPost is not None:
            try:
                comment_counts: dict[str, int] = {}
                for row in (
                    ForumPost.objects.filter(
                        topic__recording__isnull=False,
                        deleted_at__isnull=True,
                        is_pending_mod=False,
                        created_at__gte=cutoff,
                    )
                    .values("topic__recording_id")
                    .annotate(total=Count("id"))
                    .order_by("-total")[:25]
                ):
                    rid = str(row["topic__recording_id"] or "").strip()
                    if _is_valid_uuid(rid):
                        comment_counts[rid] = int(row["total"])
                if comment_counts:
                    recs_by_id = {
                        str(r.pk): r for r in base_qs.filter(pk__in=list(comment_counts.keys()))
                    }
                    most_discussed_raw = [
                        (recs_by_id[rid], cnt)
                        for rid, cnt in sorted(comment_counts.items(), key=lambda x: -x[1])
                        if rid in recs_by_id
                    ][:15]
            except (DatabaseError, ValidationError):
                most_discussed_raw = []

        if not most_discussed_raw:
            most_discussed_raw = [
                (r, int(r.comment_count or 0))
                for r in base_qs.filter(
                    Q(published_at__gte=cutoff) | Q(created_at__gte=cutoff)
                ).order_by("-comment_count", "-published_at")[:15]
            ]

    return render(
        request,
        "recordings/charts.html",
        {
            "period": period,
            "most_played": _attach_bar_percent(most_played_raw),
            "most_reacted": _attach_bar_percent(most_reacted_raw),
            "most_discussed": _attach_bar_percent(most_discussed_raw),
        },
    )


# =============================================================================
# Upload Studio & Two-Step Direct-to-Storage API
# =============================================================================


@login_required
@require_GET
def upload_page(request: HttpRequest) -> HttpResponse:
    """Render the Upload Studio page for direct-to-storage audio submission."""
    if getattr(request.user, "is_banned", False):
        raise PermissionDenied(_("Your account is currently suspended from uploading recordings."))

    cfg = SiteConfig.get_solo()
    catalog_options = _load_catalog_options()

    return render(
        request,
        "recordings/upload.html",
        {
            "max_upload_mb": cfg.max_upload_mb,
            "max_upload_bytes": int(cfg.max_upload_mb) * 1024 * 1024,
            "acoustics_choices": Recording.ACOUSTICS_CHOICES,
            "license_choices": Recording.LICENSE_CHOICES,
            "allowed_audio_extensions": ", ".join(sorted(ALLOWED_AUDIO_EXTENSIONS)),
            "is_tl0_held": (
                not user_is_moderator(request.user)
                and int(getattr(request.user, "trust_level", 0) or 0) == 0
                and bool(cfg.hold_tl0_uploads_for_mod)
            ),
            **catalog_options,
        },
    )


@require_POST
def api_upload_init(request: HttpRequest) -> JsonResponse:
    """Step 1 of direct-to-storage upload: validate metadata, store optional MIDI/cover, return UploadTarget."""
    if not request.user.is_authenticated:
        return JsonResponse({"ok": False, "error": _("Authentication required.")}, status=401)
    if getattr(request.user, "is_banned", False) or getattr(request.user, "deleted_at", None):
        return JsonResponse({"ok": False, "error": _("Your account cannot upload recordings.")}, status=403)

    is_mod = user_is_moderator(request.user)
    if not is_mod:
        if not check_rate_limit("recordings:upload_init", str(request.user.pk), limit=20, window_seconds=3600):
            return JsonResponse(
                {"ok": False, "error": _("Upload rate limit reached. Please wait before uploading again.")},
                status=429,
            )

    # Anti-spam: honeypot + timing + CAPTCHA
    hp_ok, hp_msg = validate_honeypot_and_timing(request, min_seconds=1.5)
    if not hp_ok:
        return JsonResponse({"ok": False, "error": hp_msg}, status=400)

    cap_ok, cap_msg = verify_captcha(request)
    if not cap_ok:
        return JsonResponse({"ok": False, "error": cap_msg}, status=400)

    data = _parse_request_data(request)

    title = str(data.get("title") or "").strip()
    if not title:
        return JsonResponse({"ok": False, "error": _("Please enter a title for your recording.")}, status=400)
    if len(title) > 250:
        return JsonResponse({"ok": False, "error": _("Title must be 250 characters or fewer.")}, status=400)

    if not _parse_bool(data.get("rights_confirmed"), default=False):
        return JsonResponse(
            {"ok": False, "error": _("You must confirm that you have the rights to publish this recording.")},
            status=400,
        )

    audio_filename = str(data.get("audio_filename") or "").strip()
    audio_ext = Path(audio_filename).suffix.lower()
    if not audio_filename or audio_ext not in ALLOWED_AUDIO_EXTENSIONS:
        return JsonResponse(
            {
                "ok": False,
                "error": _(
                    "Unsupported audio format. Please select a WAV, FLAC, AIFF, MP3, "
                    "OGG, Opus, M4A, or AAC file."
                ),
            },
            status=400,
        )

    try:
        audio_size_bytes = int(data.get("audio_size_bytes") or 0)
    except (ValueError, TypeError):
        audio_size_bytes = 0
    if audio_size_bytes <= 0:
        return JsonResponse({"ok": False, "error": _("Audio file appears to be empty.")}, status=400)

    cfg = SiteConfig.get_solo()
    max_upload_bytes = int(cfg.max_upload_mb) * 1024 * 1024
    if audio_size_bytes > max_upload_bytes:
        return JsonResponse(
            {
                "ok": False,
                "error": _("Audio file exceeds the maximum allowed upload size of %(max_mb)s MB.")
                % {"max_mb": cfg.max_upload_mb},
            },
            status=413,
        )

    score_url = str(data.get("score_url") or "").strip()
    youtube_url = str(data.get("youtube_url") or "").strip()
    if not _is_valid_http_url(score_url):
        return JsonResponse({"ok": False, "error": _("Score URL must be a valid http(s) URL.")}, status=400)
    if not _is_valid_http_url(youtube_url):
        return JsonResponse({"ok": False, "error": _("YouTube URL must be a valid http(s) URL.")}, status=400)

    valid_acoustics = {code for code, _ in Recording.ACOUSTICS_CHOICES}
    acoustics = str(data.get("acoustics") or "").strip()
    if acoustics and acoustics not in valid_acoustics:
        acoustics = ""

    valid_licenses = {code for code, _ in Recording.LICENSE_CHOICES}
    license_val = str(data.get("license") or Recording.LICENSE_ALL_RIGHTS).strip()
    if license_val not in valid_licenses:
        license_val = Recording.LICENSE_ALL_RIGHTS

    # Resolve optional catalog ForeignKeys
    def _lookup_fk(model_name: str, raw_pk: Any):
        pk_str = str(raw_pk or "").strip()
        if not pk_str:
            return None
        model = _get_model_safe("catalog", model_name)
        if model is None:
            return None
        try:
            return model.objects.filter(pk=pk_str).first()
        except (ValueError, TypeError, ValidationError, DatabaseError):
            return None

    composer = _lookup_fk("Composer", data.get("composer"))
    period_genre = _lookup_fk("PeriodGenre", data.get("period_genre"))
    liturgical_season = _lookup_fk("LiturgicalSeason", data.get("liturgical_season"))
    vpo_software = _lookup_fk("VPOSoftware", data.get("vpo_software"))

    sample_set_objs = []
    sample_set_ids = [sid for sid in _extract_sample_set_ids(request, data) if _is_valid_uuid(sid)]
    SampleSet = _get_model_safe("catalog", "SampleSet")
    if SampleSet is not None and sample_set_ids:
        try:
            sample_set_objs = list(
                SampleSet.objects.filter(pk__in=sample_set_ids, deleted_at__isnull=True)
            )
        except (ValueError, TypeError, ValidationError, DatabaseError):
            sample_set_objs = []

    # Validate optional MIDI and Cover Image uploads before quota check & creating DB rows
    midi_file = request.FILES.get("midi_file")
    midi_size_bytes = 0
    if midi_file is not None:
        midi_ext = Path(midi_file.name).suffix.lower()
        if midi_ext not in ALLOWED_MIDI_EXTENSIONS:
            return JsonResponse({"ok": False, "error": _("MIDI attachment must be a .mid or .midi file.")}, status=400)
        if midi_file.size > MAX_MIDI_BYTES:
            return JsonResponse({"ok": False, "error": _("MIDI file must be 5 MB or smaller.")}, status=400)
        midi_magic = midi_file.read(4)
        if hasattr(midi_file, "seek"):
            midi_file.seek(0)
        if midi_magic != b"MThd":
            return JsonResponse(
                {"ok": False, "error": _("Invalid MIDI file: missing standard MThd header.")},
                status=400,
            )
        midi_size_bytes = int(midi_file.size or 0)

    cover_image = request.FILES.get("cover_image")
    sanitized_cover = None
    cover_mime = ""
    cover_ext = ""
    cover_size_bytes = 0
    if cover_image is not None:
        try:
            sanitized_cover, cover_mime = validate_and_sanitize_image(
                cover_image,
                max_bytes=MAX_COVER_BYTES,
                max_width=2400,
                max_height=2400,
            )
        except (ValidationError, ValueError) as exc:
            err_msg = exc.messages[0] if isinstance(exc, ValidationError) and exc.messages else str(exc)
            return JsonResponse({"ok": False, "error": err_msg}, status=400)
        if cover_mime not in IMAGE_MIME_TO_EXTENSION:
            return JsonResponse(
                {"ok": False, "error": _("Cover image must be a JPG, PNG, or WebP file.")},
                status=400,
            )
        cover_ext = IMAGE_MIME_TO_EXTENSION[cover_mime]
        cover_size_bytes = int(getattr(sanitized_cover, "size", 0) or 0)

    is_admin = bool(getattr(request.user, "is_site_admin", False) or request.user.is_superuser)
    target_max_bytes = max_upload_bytes
    if not is_admin:
        remaining = int(getattr(request.user, "remaining_quota_bytes", 0) or 0)
        total_upload_bytes = audio_size_bytes + midi_size_bytes + cover_size_bytes
        if total_upload_bytes > remaining:
            return JsonResponse(
                {
                    "ok": False,
                    "error": _("This upload exceeds your remaining storage quota."),
                },
                status=413,
            )
        remaining_for_audio = max(1, remaining - midi_size_bytes - cover_size_bytes)
        target_max_bytes = min(max_upload_bytes, remaining_for_audio)

    hot_storage = get_hot_storage()

    with transaction.atomic():
        recording = Recording.objects.create(
            uploader=request.user,
            title=title,
            composer=composer,
            composer_freetext=str(data.get("composer_freetext") or "").strip()[:200],
            catalogue_number=str(data.get("catalogue_number") or "").strip()[:80],
            period_genre=period_genre,
            period_genre_freetext=str(data.get("period_genre_freetext") or "").strip()[:120],
            liturgical_season=liturgical_season,
            liturgical_season_freetext=str(data.get("liturgical_season_freetext") or "").strip()[:120],
            vpo_software=vpo_software,
            vpo_software_version=str(data.get("vpo_software_version") or "").strip()[:60],
            acoustics=acoustics,
            is_live_performance=_parse_bool(data.get("is_live_performance"), default=True),
            registration_notes=str(data.get("registration_notes") or "").strip(),
            description=str(data.get("description") or "").strip(),
            tags=str(data.get("tags") or "").strip()[:300],
            score_url=score_url,
            youtube_url=youtube_url,
            allow_download=_parse_bool(data.get("allow_download"), default=True),
            license=license_val,
            rights_confirmed=True,
            status=Recording.STATUS_UPLOADING,
        )
        if sample_set_objs:
            recording.sample_sets.set(sample_set_objs)

    # Store optional small attachments directly to HotStorageBackend & create audio upload target
    uploaded_keys: list[str] = []
    try:
        if midi_file is not None:
            if hasattr(midi_file.file, "seek"):
                midi_file.file.seek(0)
            midi_key = f"recordings/{recording.pk}/performance.mid"
            midi_meta = hot_storage.put_stream(
                midi_key,
                midi_file.file,
                content_type="audio/midi",
                max_bytes=MAX_MIDI_BYTES,
            )
            uploaded_keys.append(midi_meta.key)
            MediaAsset.objects.create(
                recording=recording,
                role=MediaAsset.ROLE_MIDI,
                storage_tier=MediaAsset.TIER_HOT,
                storage_backend=hot_storage.backend_name,
                object_key=midi_meta.key,
                original_filename=Path(midi_file.name).name[:255],
                mime_type="audio/midi",
                size_bytes=midi_meta.size_bytes,
            )

        if sanitized_cover is not None and cover_image is not None:
            if hasattr(sanitized_cover, "seek"):
                sanitized_cover.seek(0)
            cover_key = f"recordings/{recording.pk}/cover{cover_ext}"
            cover_meta = hot_storage.put_stream(
                cover_key,
                sanitized_cover,
                content_type=cover_mime,
                max_bytes=MAX_COVER_BYTES,
            )
            uploaded_keys.append(cover_meta.key)
            MediaAsset.objects.create(
                recording=recording,
                role=MediaAsset.ROLE_COVER,
                storage_tier=MediaAsset.TIER_HOT,
                storage_backend=hot_storage.backend_name,
                object_key=cover_meta.key,
                original_filename=f"{Path(cover_image.name).stem[:240]}{cover_ext}",
                mime_type=cover_mime,
                size_bytes=cover_meta.size_bytes,
            )

        audio_content_type = _audio_mime_for_extension(audio_ext)
        raw_key = f"recordings/{recording.pk}/raw{audio_ext}"
        upload_target = hot_storage.create_upload_target(
            key=raw_key,
            content_type=audio_content_type,
            max_bytes=target_max_bytes,
            ttl=900,
        )
    except UploadTooLargeError as exc:
        for key in uploaded_keys:
            try:
                hot_storage.delete(key)
            except Exception:  # noqa: BLE001
                logger.exception("Failed cleaning up attachment %s after oversize error", key)
        try:
            recording.delete()
        except DatabaseError:
            recording.status = Recording.STATUS_FAILED
            recording.save(update_fields=["status"])
        return JsonResponse({"ok": False, "error": str(exc)}, status=413)
    except (StorageError, OSError):
        logger.exception("Storage error initializing upload for recording %s", recording.pk)
        for key in uploaded_keys:
            try:
                hot_storage.delete(key)
            except Exception:  # noqa: BLE001
                logger.exception("Failed cleaning up attachment %s after storage error", key)
        try:
            recording.delete()
        except DatabaseError:
            recording.status = Recording.STATUS_FAILED
            recording.save(update_fields=["status"])
        return JsonResponse(
            {"ok": False, "error": _("Storage service is temporarily unavailable. Please try again.")},
            status=503,
        )

    return JsonResponse(
        {
            "ok": True,
            "recording_id": str(recording.pk),
            "detail_url": recording.get_absolute_url(),
            "complete_url": reverse("recordings:api_upload_complete", kwargs={"pk": recording.pk}),
            "upload_target": {
                "method": upload_target.method,
                "url": upload_target.url,
                "headers": upload_target.headers,
                "object_key": upload_target.object_key,
                "direct": upload_target.direct,
            },
        },
        status=201,
    )


@require_POST
def api_upload_complete(request: HttpRequest, pk) -> JsonResponse:
    """Step 3 of direct-to-storage upload: verify stored bytes, create raw MediaAsset, enqueue TranscodeJob."""
    if not request.user.is_authenticated:
        return JsonResponse({"ok": False, "error": _("Authentication required.")}, status=401)

    if not check_rate_limit("upload_complete", str(request.user.pk), limit=30, window_seconds=3600):
        return JsonResponse(
            {"ok": False, "error": _("Upload completion rate limit reached. Please wait before retrying.")},
            status=429,
        )

    rec_meta = (
        Recording.objects.filter(pk=pk, deleted_at__isnull=True)
        .values("id", "uploader_id", "status")
        .first()
    )
    if rec_meta is None:
        raise Http404(_("Recording not found."))
    if rec_meta["uploader_id"] != request.user.id and not user_is_moderator(request.user):
        return JsonResponse({"ok": False, "error": _("Forbidden.")}, status=403)
    if rec_meta["status"] not in (Recording.STATUS_UPLOADING, Recording.STATUS_FAILED):
        return JsonResponse(
            {
                "ok": False,
                "error": _("Recording is already in '%(status)s' state.") % {"status": rec_meta["status"]},
            },
            status=400,
        )

    data = _parse_request_data(request)
    raw_key_input = str(data.get("object_key") or "").strip()
    expected_prefix = f"recordings/{rec_meta['id']}/raw"

    try:
        object_key = sanitize_object_key(raw_key_input)
    except InvalidKeyError:
        return JsonResponse({"ok": False, "error": _("Invalid or missing object_key.")}, status=400)

    if not object_key.startswith(expected_prefix):
        return JsonResponse(
            {"ok": False, "error": _("Uploaded object key does not match this recording.")},
            status=400,
        )

    obj_ext = Path(object_key).suffix.lower()
    if obj_ext not in ALLOWED_AUDIO_EXTENSIONS:
        return JsonResponse(
            {"ok": False, "error": _("Unsupported audio file extension.")},
            status=400,
        )

    hot_storage = get_hot_storage()
    cfg = SiteConfig.get_solo()
    max_upload_bytes = int(cfg.max_upload_mb) * 1024 * 1024
    original_filename = Path(
        str(data.get("original_filename") or object_key).strip()
    ).name[:255]
    mime_type = _audio_mime_for_extension(obj_ext)

    # Perform remote storage HEAD verification BEFORE acquiring DB row locks
    try:
        meta = hot_storage.head(object_key)
    except (StorageError, OSError):
        logger.exception("Storage error verifying uploaded raw object %s", object_key)
        return JsonResponse(
            {"ok": False, "error": _("Storage service is temporarily unavailable. Please try again.")},
            status=503,
        )
    if meta is None or meta.size_bytes <= 0:
        return JsonResponse(
            {"ok": False, "error": _("Uploaded audio file was not found in storage. Please retry.")},
            status=400,
        )

    if meta.size_bytes > max_upload_bytes:
        try:
            hot_storage.delete(object_key)
        except Exception:  # noqa: BLE001
            logger.exception("Failed deleting oversized raw object %s", object_key)
        return JsonResponse(
            {
                "ok": False,
                "error": _("Uploaded file exceeds maximum size (%(max_mb)s MB).")
                % {"max_mb": cfg.max_upload_mb},
            },
            status=413,
        )

    quota_exceeded = False
    User = get_user_model()
    with transaction.atomic():
        uploader = User.objects.select_for_update().get(pk=rec_meta["uploader_id"])
        recording = (
            Recording.objects.select_for_update()
            .filter(pk=pk, deleted_at__isnull=True)
            .first()
        )
        if recording is None:
            raise Http404(_("Recording not found."))

        if recording.status not in (Recording.STATUS_UPLOADING, Recording.STATUS_FAILED):
            return JsonResponse(
                {
                    "ok": False,
                    "error": _("Recording is already in '%(status)s' state.") % {"status": recording.status},
                },
                status=400,
            )

        if not getattr(uploader, "is_site_admin", False) and not uploader.is_superuser:
            remaining = int(getattr(uploader, "remaining_quota_bytes", 0) or 0)
            if meta.size_bytes > remaining:
                quota_exceeded = True

        if not quota_exceeded:
            raw_asset = MediaAsset.objects.create(
                recording=recording,
                role=MediaAsset.ROLE_RAW,
                storage_tier=MediaAsset.TIER_HOT,
                storage_backend=hot_storage.backend_name,
                object_key=meta.key,
                original_filename=original_filename,
                mime_type=mime_type,
                size_bytes=meta.size_bytes,
            )
            recording.status = Recording.STATUS_PROCESSING
            recording.save(update_fields=["status"])

            User.objects.filter(pk=uploader.pk).update(
                storage_used_bytes=F("storage_used_bytes") + meta.size_bytes
            )

            job = TranscodeJob.objects.create(
                recording=recording,
                job_type=TranscodeJob.JOB_TRANSCODE,
                status=TranscodeJob.STATUS_QUEUED,
                payload={"raw_asset_id": str(raw_asset.id)},
            )

    if quota_exceeded:
        try:
            hot_storage.delete(object_key)
        except Exception:  # noqa: BLE001
            logger.exception("Failed deleting over-quota raw object %s", object_key)
        return JsonResponse(
            {"ok": False, "error": _("Uploaded file exceeds your remaining storage quota.")},
            status=413,
        )

    AuditLog.record(
        actor=request.user,
        action="recording.upload_queued",
        target_type="recording",
        target_id=str(recording.pk),
        summary=f"Queued transcode job {job.id} for recording '{recording.title}' ({meta.size_bytes} bytes).",
        metadata={
            "recording_id": str(recording.pk),
            "job_id": str(job.id),
            "size_bytes": meta.size_bytes,
            "backend": hot_storage.backend_name,
        },
        request=request,
    )

    return JsonResponse(
        {
            "ok": True,
            "recording_id": str(recording.pk),
            "status": recording.status,
            "job_id": str(job.id),
            "job_status_url": reverse(
                "media_pipeline:job_status", kwargs={"recording_id": recording.pk}
            ),
            "detail_url": recording.get_absolute_url(),
        },
        status=200,
    )


# =============================================================================
# Recording Detail, Play Counter, Edit, Flag, and Soft Delete
# =============================================================================


@require_GET
def detail(request: HttpRequest, pk) -> HttpResponse:
    """Recording detail page: player, audio specs, sample sets, reactions, playlists, and forum thread."""
    recording = get_object_or_404(
        Recording.objects.select_related(
            "uploader",
            "composer",
            "period_genre",
            "liturgical_season",
            "vpo_software",
        ).prefetch_related("sample_sets", "media_assets"),
        pk=pk,
    )

    is_mod = user_is_moderator(request.user)
    is_owner = bool(request.user.is_authenticated and recording.uploader_id == request.user.id)

    if recording.deleted_at is not None and not is_mod:
        raise Http404(_("Recording not found."))

    if recording.status != Recording.STATUS_PUBLISHED and not (is_owner or is_mod):
        raise Http404(_("Recording is not yet published."))

    latest_job = None
    latest_job_error = ""
    if recording.status in (Recording.STATUS_UPLOADING, Recording.STATUS_PROCESSING, Recording.STATUS_FAILED):
        latest_job = (
            TranscodeJob.objects.filter(recording=recording)
            .order_by("-created_at")
            .first()
        )
        if latest_job is not None and latest_job.error_log:
            if request.user.is_authenticated and (
                getattr(request.user, "is_staff", False)
                or getattr(request.user, "is_superuser", False)
            ):
                latest_job_error = latest_job.error_log
            elif is_owner or is_mod:
                latest_job_error = _sanitize_job_error_for_user(latest_job.error_log)

    # Linked Forum Topic & nested thread tree
    forum_topic = None
    post_tree = []
    has_nested_thread_partial = False
    try:
        get_template("forum/partials/nested_thread.html")
        has_nested_thread_partial = True
    except TemplateDoesNotExist:
        has_nested_thread_partial = False

    ForumTopic = _get_model_safe("forum", "ForumTopic")
    if ForumTopic is not None:
        try:
            forum_topic = (
                ForumTopic.objects.select_related("category", "author")
                .filter(recording=recording, deleted_at__isnull=True)
                .first()
            )
            if forum_topic is not None:
                from apps.forum.services import build_post_tree

                posts_qs = forum_topic.posts.select_related("author").order_by("created_at")
                post_tree = build_post_tree(
                    posts_qs,
                    include_pending_for_user=(
                        request.user if request.user.is_authenticated else None
                    ),
                    is_moderator=is_mod,
                )
        except Exception:  # noqa: BLE001
            logger.exception("Failed loading linked forum thread for recording %s", recording.pk)

    user_playlists = []
    user_recitals = []
    if request.user.is_authenticated:
        user_playlists = list(
            Playlist.objects.filter(owner=request.user, deleted_at__isnull=True).order_by("-created_at")
        )
        user_recitals = list(
            Recital.objects.filter(curator=request.user, deleted_at__isnull=True).order_by("-created_at")
        )

    recitals_featuring = list(
        Recital.objects.filter(
            items__recording=recording,
            is_public=True,
            deleted_at__isnull=True,
        )
        .select_related("curator")
        .distinct()[:5]
    )

    can_flag = bool(
        request.user.is_authenticated
        and not is_owner
        and getattr(request.user, "can_flag_content", False)
    )

    return render(
        request,
        "recordings/detail.html",
        {
            "recording": recording,
            "latest_job": latest_job,
            "latest_job_error": latest_job_error,
            "job_status_url": reverse(
                "media_pipeline:job_status", kwargs={"recording_id": recording.pk}
            ),
            "is_owner": is_owner,
            "can_edit": is_owner or is_mod,
            "can_delete": is_owner or is_mod,
            "can_flag": can_flag,
            "can_moderate": is_mod,
            "topic": forum_topic,
            "post_tree": post_tree,
            "next_url": recording.get_absolute_url(),
            "has_nested_thread_partial": has_nested_thread_partial,
            "user_playlists": user_playlists,
            "user_recitals": user_recitals,
            "recitals_featuring": recitals_featuring,
        },
    )


@login_required
def edit_recording(request: HttpRequest, pk) -> HttpResponse:
    """Allow uploader or moderator to edit a recording's metadata."""
    recording = get_object_or_404(Recording, pk=pk, deleted_at__isnull=True)
    is_mod = user_is_moderator(request.user)
    if recording.uploader_id != request.user.id and not is_mod:
        raise PermissionDenied(_("You do not have permission to edit this recording."))

    form = RecordingEditForm(request.POST or None, instance=recording)
    if request.method == "POST" and form.is_valid():
        updated = form.save()
        sync_recording_search_index(updated)
        AuditLog.record(
            actor=request.user,
            action="recording.edit",
            target_type="recording",
            target_id=str(updated.pk),
            summary=f"Updated metadata for recording '{updated.title}'.",
            metadata={"recording_id": str(updated.pk)},
            request=request,
        )
        messages.success(request, _("Recording details updated."))
        return redirect(updated.get_absolute_url())

    return render(
        request,
        "recordings/edit.html",
        {
            "recording": recording,
            "form": form,
        },
    )


@require_POST
def record_play(request: HttpRequest, pk) -> JsonResponse:
    """Receive >=30s cumulative play beacon from static/js/player.js and deduplicate."""
    client_ip = get_client_ip(request) or "unknown"
    if not check_rate_limit("record_play", client_ip, limit=120, window_seconds=3600):
        return JsonResponse({"ok": False, "error": _("Rate limit exceeded.")}, status=429)

    recording = get_object_or_404(
        Recording,
        pk=pk,
        status=Recording.STATUS_PUBLISHED,
        deleted_at__isnull=True,
    )
    counted = record_verified_play(recording, request)
    recording.refresh_from_db(fields=["play_count"])
    return JsonResponse(
        {
            "ok": True,
            "counted": counted,
            "play_count": recording.play_count,
        }
    )


@login_required
@require_POST
def delete_recording(request: HttpRequest, pk) -> HttpResponse:
    """Soft-delete a recording by uploader or moderator and schedule delayed asset purge."""
    recording = get_object_or_404(Recording, pk=pk, deleted_at__isnull=True)
    is_mod = user_is_moderator(request.user)
    if recording.uploader_id != request.user.id and not is_mod:
        raise PermissionDenied(_("You do not have permission to delete this recording."))

    title = recording.title
    soft_delete_recording(recording, actor=request.user, request=request)
    messages.success(request, _('Recording "%(title)s" has been deleted.') % {"title": title})
    return redirect("recordings:home")


@login_required
@require_POST
def start_discussion(request: HttpRequest, pk) -> HttpResponse:
    """Lazily create a linked forum thread (and optional first comment) for deferred-discussion recordings."""
    recording = get_object_or_404(
        Recording,
        pk=pk,
        status=Recording.STATUS_PUBLISHED,
        deleted_at__isnull=True,
    )
    if not check_rate_limit("start_discussion", str(request.user.pk), limit=15, window_seconds=3600):
        messages.error(request, _("You have started too many discussions recently. Please wait a little while."))
        return redirect(recording.get_absolute_url())

    from apps.forum.services import create_forum_post, ensure_recording_topic

    topic = ensure_recording_topic(recording)
    body = (request.POST.get("body_markdown") or "").strip()
    if body:
        post, err = create_forum_post(
            topic=topic,
            author=request.user,
            body_markdown=body,
            parent=None,
            request=request,
        )
        if err:
            messages.error(request, err)
        elif post and post.is_pending_mod:
            messages.info(request, _("Your comment is awaiting moderator approval."))
        else:
            messages.success(request, _("Discussion started and comment posted."))
    else:
        messages.success(request, _("Discussion thread created."))
    return redirect(f"{recording.get_absolute_url()}#discussion")


@login_required
@require_POST
def flag_recording(request: HttpRequest, pk) -> HttpResponse:
    """Submit a community report/flag on a recording to the Moderation Queue."""
    recording = get_object_or_404(
        Recording,
        pk=pk,
        status=Recording.STATUS_PUBLISHED,
        deleted_at__isnull=True,
    )
    if not getattr(request.user, "can_flag_content", False):
        messages.error(request, _("Trust Level 1 or higher is required to flag content."))
        return redirect(recording.get_absolute_url())

    if not check_rate_limit("recordings:flag", str(request.user.pk), limit=10, window_seconds=3600):
        messages.error(request, _("You have submitted too many reports recently. Please try later."))
        return redirect(recording.get_absolute_url())

    details = (request.POST.get("details") or "").strip()[:1000]
    if not details:
        messages.error(request, _("Please provide a brief reason for flagging this recording."))
        return redirect(recording.get_absolute_url())

    item = ModerationItem.objects.create(
        reason=ModerationItem.Reason.USER_FLAG,
        status=ModerationItem.Status.PENDING,
        target_type=ModerationItem.TargetType.RECORDING,
        target_id=str(recording.pk),
        reported_by=request.user,
        details=f"Flagged recording '{recording.title}': {details}",
    )
    AuditLog.record(
        actor=request.user,
        action="recording.flagged",
        target_type="recording",
        target_id=str(recording.pk),
        summary=f"User {request.user.username} flagged recording '{recording.title}'.",
        metadata={"moderation_item_id": str(item.id), "details": details},
        request=request,
    )
    messages.success(request, _("Thank you. Your report has been sent to the moderators."))
    return redirect(recording.get_absolute_url())


# =============================================================================
# Recitals (Multi-Movement Works / Albums)
# =============================================================================


@require_GET
def recital_list(request: HttpRequest) -> HttpResponse:
    """List public recitals (plus the signed-in curator's private recitals)."""
    qs = Recital.objects.filter(deleted_at__isnull=True).select_related("curator").annotate(
        item_count=Count("items")
    )
    if request.user.is_authenticated:
        qs = qs.filter(Q(is_public=True) | Q(curator=request.user))
    else:
        qs = qs.filter(is_public=True)

    paginator = Paginator(qs.order_by("-created_at"), 18)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "recordings/recital_list.html",
        {
            "page_obj": page_obj,
        },
    )


@login_required
def recital_create(request: HttpRequest) -> HttpResponse:
    """Create a new multi-movement Recital / Album."""
    form = RecitalForm(request.POST or None)
    if request.method == "POST":
        if not check_rate_limit("recordings:recital_create", str(request.user.pk), limit=20, window_seconds=3600):
            form.add_error(
                None,
                _("You have created too many recitals recently. Please wait before creating another."),
            )
        elif form.is_valid():
            recital = form.save(commit=False)
            recital.curator = request.user
            recital.save()
            messages.success(request, _('Recital "%(title)s" created.') % {"title": recital.title})
            return redirect(recital.get_absolute_url())

    return render(
        request,
        "recordings/recital_form.html",
        {
            "form": form,
        },
    )


@require_GET
def recital_detail(request: HttpRequest, pk) -> HttpResponse:
    """Display a Recital and its ordered movements with instant playback."""
    recital = get_object_or_404(
        Recital.objects.select_related("curator"),
        pk=pk,
        deleted_at__isnull=True,
    )
    is_mod = user_is_moderator(request.user)
    can_manage = bool(
        request.user.is_authenticated and (recital.curator_id == request.user.id or is_mod)
    )
    if not recital.is_public and not can_manage:
        raise Http404(_("Recital not found."))

    items = list(
        recital.items.select_related(
            "recording",
            "recording__uploader",
            "recording__composer",
        )
        .prefetch_related("recording__sample_sets", "recording__media_assets")
        .filter(
            recording__deleted_at__isnull=True,
            recording__status=Recording.STATUS_PUBLISHED,
        )
        .order_by("position", "id")
    )
    total_duration_sec = sum(int(item.recording.duration_sec or 0) for item in items)

    available_recordings = []
    if can_manage:
        available_recordings = list(
            Recording.objects.filter(
                status=Recording.STATUS_PUBLISHED,
                deleted_at__isnull=True,
            )
            .select_related("composer", "uploader")
            .order_by("-published_at", "-created_at")[:100]
        )

    return render(
        request,
        "recordings/recital_detail.html",
        {
            "recital": recital,
            "items": items,
            "total_duration_sec": total_duration_sec,
            "can_manage": can_manage,
            "available_recordings": available_recordings,
        },
    )


@login_required
@require_POST
def recital_add_item(request: HttpRequest, pk) -> HttpResponse:
    """Add a published recording as a movement inside a Recital."""
    recital = get_object_or_404(Recital, pk=pk, deleted_at__isnull=True)
    if recital.curator_id != request.user.id and not user_is_moderator(request.user):
        raise PermissionDenied(_("Only the recital curator or a moderator may edit movements."))

    recording_id = (request.POST.get("recording_id") or "").strip()
    movement_label = (request.POST.get("movement_label") or "").strip()[:160]
    next_url = _safe_next_url(request, recital.get_absolute_url())

    try:
        recording_uuid = uuid.UUID(recording_id)
    except (ValueError, TypeError):
        messages.error(request, _("Please select a published recording to add."))
        return redirect(next_url)

    recording = Recording.objects.filter(
        pk=recording_uuid,
        status=Recording.STATUS_PUBLISHED,
        deleted_at__isnull=True,
    ).first()
    if recording is None:
        messages.error(request, _("Please select a published recording to add."))
        return redirect(next_url)

    raw_pos = (request.POST.get("position") or "").strip()
    if raw_pos.isdigit() and int(raw_pos) > 0:
        position = min(int(raw_pos), 32000)
    else:
        max_pos = recital.items.aggregate(m=Max("position"))["m"] or 0
        position = max_pos + 1

    RecitalItem.objects.create(
        recital=recital,
        recording=recording,
        position=position,
        movement_label=movement_label,
    )
    messages.success(
        request,
        _('Added "%(recording)s" to recital "%(recital)s".')
        % {"recording": recording.title, "recital": recital.title},
    )
    return redirect(next_url)


@login_required
@require_POST
def recital_remove_item(request: HttpRequest, pk, item_id: int) -> HttpResponse:
    """Remove a movement item from a Recital."""
    recital = get_object_or_404(Recital, pk=pk, deleted_at__isnull=True)
    if recital.curator_id != request.user.id and not user_is_moderator(request.user):
        raise PermissionDenied(_("Only the recital curator or a moderator may edit movements."))

    item = get_object_or_404(RecitalItem, pk=item_id, recital=recital)
    item.delete()
    messages.success(request, _("Movement removed from recital."))
    return redirect(recital.get_absolute_url())


# =============================================================================
# Playlists
# =============================================================================


@require_GET
def playlist_list(request: HttpRequest) -> HttpResponse:
    """List public playlists alongside the signed-in user's personal playlists."""
    public_qs = (
        Playlist.objects.filter(is_public=True, deleted_at__isnull=True)
        .select_related("owner")
        .annotate(item_count=Count("items"))
        .order_by("-created_at")
    )
    paginator = Paginator(public_qs, 18)
    page_obj = paginator.get_page(request.GET.get("page"))

    my_playlists = []
    if request.user.is_authenticated:
        my_playlists = list(
            Playlist.objects.filter(owner=request.user, deleted_at__isnull=True)
            .annotate(item_count=Count("items"))
            .order_by("-created_at")
        )

    return render(
        request,
        "recordings/playlist_list.html",
        {
            "page_obj": page_obj,
            "my_playlists": my_playlists,
        },
    )


@login_required
def playlist_create(request: HttpRequest) -> HttpResponse:
    """Create a new listening Playlist."""
    form = PlaylistForm(request.POST or None)
    if request.method == "POST":
        if not check_rate_limit("recordings:playlist_create", str(request.user.pk), limit=20, window_seconds=3600):
            form.add_error(
                None,
                _("You have created too many playlists recently. Please wait before creating another."),
            )
        elif form.is_valid():
            playlist = form.save(commit=False)
            playlist.owner = request.user
            playlist.save()
            messages.success(request, _('Playlist "%(title)s" created.') % {"title": playlist.title})
            return redirect(playlist.get_absolute_url())

    return render(
        request,
        "recordings/playlist_form.html",
        {
            "form": form,
        },
    )


@require_GET
def playlist_detail(request: HttpRequest, pk) -> HttpResponse:
    """Display a Playlist and its ordered recordings."""
    playlist = get_object_or_404(
        Playlist.objects.select_related("owner"),
        pk=pk,
        deleted_at__isnull=True,
    )
    is_mod = user_is_moderator(request.user)
    can_manage = bool(
        request.user.is_authenticated and (playlist.owner_id == request.user.id or is_mod)
    )
    if not playlist.is_public and not can_manage:
        raise Http404(_("Playlist not found."))

    items = list(
        playlist.items.select_related(
            "recording",
            "recording__uploader",
            "recording__composer",
        )
        .prefetch_related("recording__sample_sets", "recording__media_assets")
        .filter(
            recording__deleted_at__isnull=True,
            recording__status=Recording.STATUS_PUBLISHED,
        )
        .order_by("position", "added_at")
    )
    total_duration_sec = sum(int(item.recording.duration_sec or 0) for item in items)

    available_recordings = []
    if can_manage:
        available_recordings = list(
            Recording.objects.filter(
                status=Recording.STATUS_PUBLISHED,
                deleted_at__isnull=True,
            )
            .select_related("composer", "uploader")
            .order_by("-published_at", "-created_at")[:100]
        )

    return render(
        request,
        "recordings/playlist_detail.html",
        {
            "playlist": playlist,
            "items": items,
            "total_duration_sec": total_duration_sec,
            "can_manage": can_manage,
            "available_recordings": available_recordings,
        },
    )


@login_required
@require_POST
def playlist_add_item(request: HttpRequest) -> HttpResponse:
    """Add a published recording to one of the user's playlists."""
    playlist_id = (request.POST.get("playlist_id") or "").strip()
    recording_id = (request.POST.get("recording_id") or "").strip()
    fallback_url = reverse("recordings:playlist_list")

    try:
        playlist_uuid = uuid.UUID(playlist_id)
    except (ValueError, TypeError):
        messages.error(request, _("Selected playlist could not be found."))
        return redirect(_safe_next_url(request, fallback_url))

    playlist = Playlist.objects.filter(pk=playlist_uuid, deleted_at__isnull=True).first()
    if playlist is None:
        messages.error(request, _("Selected playlist could not be found."))
        return redirect(_safe_next_url(request, fallback_url))

    if playlist.owner_id != request.user.id and not user_is_moderator(request.user):
        raise PermissionDenied(_("You can only add tracks to your own playlists."))

    next_url = _safe_next_url(request, playlist.get_absolute_url())
    try:
        recording_uuid = uuid.UUID(recording_id)
    except (ValueError, TypeError):
        messages.error(request, _("Recording could not be found or is not published."))
        return redirect(next_url)

    recording = Recording.objects.filter(
        pk=recording_uuid,
        status=Recording.STATUS_PUBLISHED,
        deleted_at__isnull=True,
    ).first()
    if recording is None:
        messages.error(request, _("Recording could not be found or is not published."))
        return redirect(next_url)

    already_in = PlaylistItem.objects.filter(playlist=playlist, recording=recording).exists()
    if already_in:
        messages.info(
            request,
            _('"%(recording)s" is already in "%(playlist)s".')
            % {"recording": recording.title, "playlist": playlist.title},
        )
        return redirect(next_url)

    max_pos = playlist.items.aggregate(m=Max("position"))["m"] or 0
    PlaylistItem.objects.create(
        playlist=playlist,
        recording=recording,
        position=max_pos + 1,
    )
    messages.success(
        request,
        _('Added "%(recording)s" to "%(playlist)s".')
        % {"recording": recording.title, "playlist": playlist.title},
    )
    return redirect(next_url)


@login_required
@require_POST
def playlist_remove_item(request: HttpRequest, pk, item_id: int) -> HttpResponse:
    """Remove a track from a Playlist."""
    playlist = get_object_or_404(Playlist, pk=pk, deleted_at__isnull=True)
    if playlist.owner_id != request.user.id and not user_is_moderator(request.user):
        raise PermissionDenied(_("You can only remove tracks from your own playlists."))

    item = get_object_or_404(PlaylistItem, pk=item_id, playlist=playlist)
    item.delete()
    messages.success(request, _("Track removed from playlist."))
    return redirect(playlist.get_absolute_url())
