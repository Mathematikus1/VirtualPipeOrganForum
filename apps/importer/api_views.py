"""Token-authenticated JSON API for migrating profiles, sample sets, and recordings."""
from __future__ import annotations

import json
import logging
import mimetypes
import tempfile
from datetime import datetime, time
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt

from apps.catalog.models import (
    Composer,
    LiturgicalSeason,
    PeriodGenre,
    SampleSet,
    VPOSoftware,
)
from apps.catalog.services import user_can_create_sample_set
from apps.core.antispam import check_rate_limit, get_client_ip
from apps.core.models import AuditLog, ModerationItem, SiteConfig
from apps.importer.models import ImportToken
from apps.media_pipeline.models import MediaAsset, TranscodeJob
from apps.media_pipeline.storage import (
    InvalidKeyError,
    StorageError,
    UploadTarget,
    get_hot_storage,
    sanitize_object_key,
)
from apps.recordings.models import Recording

logger = logging.getLogger(__name__)

DEFAULT_EXTERNAL_SOURCE = "contrebombarde_legacy"
ALLOWED_IMPORT_AUDIO_EXTENSIONS = frozenset(
    {".wav", ".flac", ".aiff", ".aif", ".mp3", ".m4a", ".ogg", ".opus"}
)
ALLOWED_MIDI_EXTENSIONS = frozenset({".mid", ".midi"})
MAX_MIDI_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_IMPORT_SAMPLE_SETS = 100
MAX_IMPORT_PLAYLIST_ITEMS = 500

AUDIO_EXTENSION_MIME_TYPES: dict[str, str] = {
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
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


def _verify_midi_magic(hot_storage, object_key: str) -> bool:
    """Return True iff the stored MIDI object starts with the standard 'MThd' header."""
    if hasattr(hot_storage, "resolve_path"):
        try:
            path = hot_storage.resolve_path(object_key)
            with path.open("rb") as fh:
                return fh.read(4) == b"MThd"
        except OSError:
            return False
    if hasattr(hot_storage, "_get_client") and hasattr(hot_storage, "bucket_name"):
        try:
            resp = hot_storage._get_client().get_object(
                Bucket=hot_storage.bucket_name,
                Key=object_key,
                Range="bytes=0-3",
            )
            return resp["Body"].read(4) == b"MThd"
        except Exception:  # noqa: BLE001
            return False
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "check.mid"
            hot_storage.get_to_file(object_key, dest)
            with dest.open("rb") as fh:
                return fh.read(4) == b"MThd"
    except Exception:  # noqa: BLE001
        return False


def _get_allowed_import_origins() -> set[str]:
    allowed: set[str] = set()
    raw_import = getattr(settings, "IMPORT_API_ALLOWED_ORIGINS", ())
    if isinstance(raw_import, str):
        items = [o.strip() for o in raw_import.split(",") if o.strip()]
    elif raw_import:
        items = [str(o).strip() for o in raw_import if str(o).strip()]
    else:
        items = []
    for o in items:
        allowed.add(o.rstrip("/"))
    for o in getattr(settings, "CSRF_TRUSTED_ORIGINS", ()) or ():
        s = str(o).strip().rstrip("/")
        if s:
            allowed.add(s)
    return allowed


def _is_allowed_import_origin(origin: str) -> bool:
    if not origin:
        return False
    clean = origin.strip().rstrip("/")
    if clean.startswith(("chrome-extension://", "moz-extension://")):
        return True
    if clean in _get_allowed_import_origins():
        return True
    if getattr(settings, "DEBUG", False):
        try:
            parsed = urlparse(clean)
        except ValueError:
            return False
        if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1"):
            return True
    return False


def _apply_cors_headers(request: HttpRequest, response: HttpResponse) -> HttpResponse:
    """Attach restricted CORS headers for approved browser extensions and trusted origins."""
    origin = (request.headers.get("Origin") or "").strip()
    if origin and _is_allowed_import_origin(origin):
        response["Access-Control-Allow-Origin"] = origin
        response["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-Import-Token"
        response["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    if origin:
        existing_vary = response.get("Vary", "")
        if "Origin" not in existing_vary:
            response["Vary"] = f"{existing_vary}, Origin" if existing_vary else "Origin"
    return response


def _extract_raw_token(request: HttpRequest) -> str:
    """Extract a raw personal import token from Authorization Bearer or X-Import-Token."""
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header:
        parts = auth_header.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    return (request.headers.get("X-Import-Token") or "").strip()


def import_token_required(view_func):
    """Authenticate an import API request via Personal Import Token, enforce CORS & rate limits."""

    @csrf_exempt
    @wraps(view_func)
    def _wrapped(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if request.method == "OPTIONS":
            return _apply_cors_headers(request, HttpResponse(status=204))

        raw_token = _extract_raw_token(request)
        token = ImportToken.authenticate(raw_token)
        if token is None:
            client_ip = get_client_ip(request) or "unknown"
            if not check_rate_limit("import_auth_fail", client_ip, limit=20, window_seconds=900):
                return _apply_cors_headers(
                    request,
                    JsonResponse(
                        {
                            "ok": False,
                            "error": "Too many failed authentication attempts. Please retry later.",
                        },
                        status=429,
                    ),
                )
            return _apply_cors_headers(
                request,
                JsonResponse(
                    {"ok": False, "error": "Invalid, expired, or revoked import token."},
                    status=401,
                ),
            )

        user = token.user
        if not check_rate_limit("import_api", str(user.pk), limit=300, window_seconds=3600):
            return _apply_cors_headers(
                request,
                JsonResponse(
                    {"ok": False, "error": "Import API rate limit exceeded. Please retry later."},
                    status=429,
                ),
            )

        request.import_user = user  # type: ignore[attr-defined]
        request.import_token = token  # type: ignore[attr-defined]

        response = view_func(request, *args, **kwargs)
        return _apply_cors_headers(request, response)

    return _wrapped


def _parse_json_body(request: HttpRequest) -> tuple[dict[str, Any] | None, str]:
    """Decode a JSON object request body cleanly."""
    if not request.body:
        return {}, ""
    try:
        parsed = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, "Request body must be valid UTF-8 JSON."
    if not isinstance(parsed, dict):
        return None, "JSON payload must be an object."
    return parsed, ""


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _clean_optional_http_url(raw: Any, max_length: int = 200) -> str:
    """Return a validated http(s) URL string, or empty string if absent/invalid."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower().startswith("www."):
        text = f"https://{text}"
    try:
        parsed = urlparse(text)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return text[:max_length]


def _parse_original_published_at(raw: Any) -> datetime | None:
    """Parse an ISO-8601 date or datetime string and clamp it to <= timezone.now()."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None

    dt = parse_datetime(text)
    if dt is None:
        parsed_d = parse_date(text)
        if parsed_d is not None:
            dt = datetime.combine(parsed_d, time(12, 0))
    if dt is None:
        return None

    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.utc)

    now = timezone.now()
    if dt > now:
        return now
    return dt


def _resolve_or_create_sample_set(
    item: Any,
    user,
    *,
    create_missing: bool = True,
) -> tuple[SampleSet | None, str, str]:
    """Match an existing active SampleSet by name/slug or create one if permitted.

    Returns ``(sample_set_or_None, outcome, label)`` where outcome is one of
    ``"matched"``, ``"created"``, ``"unmatched"``, or ``"ignored"``.
    """
    if isinstance(item, str):
        entry: dict[str, Any] = {"name": item}
    elif isinstance(item, dict):
        entry = item
    else:
        return None, "ignored", ""

    name = str(entry.get("name") or "").strip()[:200]
    raw_slug = str(entry.get("slug") or "").strip()[:220]
    producer = str(entry.get("producer") or "").strip()[:160]

    if not name and not raw_slug:
        return None, "ignored", ""

    is_privileged = bool(
        getattr(user, "is_curator", False)
        or getattr(user, "is_moderator", False)
        or getattr(user, "is_staff", False)
        or getattr(user, "is_superuser", False)
    )
    active_qs = SampleSet.objects.filter(deleted_at__isnull=True)
    if not is_privileged:
        active_qs = active_qs.filter(Q(is_pending_mod=False) | Q(created_by=user))
    matched: SampleSet | None = None

    if name:
        name_matches = active_qs.filter(name__iexact=name)
        if producer:
            matched = name_matches.filter(producer__iexact=producer).first()
        if matched is None:
            matched = name_matches.first()

    if matched is None and raw_slug:
        matched = active_qs.filter(slug__iexact=raw_slug).first()

    if matched is None and name:
        derived_slug = slugify(name)[:220]
        if derived_slug:
            matched = active_qs.filter(slug__iexact=derived_slug).first()

    if matched is not None:
        return matched, "matched", matched.name

    label = name or raw_slug
    if not create_missing or not name:
        return None, "unmatched", label

    if not user_can_create_sample_set(user):
        return None, "unmatched", label

    if not check_rate_limit(
        "importer:create_sample_set",
        str(user.pk),
        limit=30,
        window_seconds=3600,
    ):
        return None, "unmatched", label

    valid_acoustics = set(SampleSet.Acoustics.values)
    acoustics = str(entry.get("acoustics") or "").strip().lower()
    if acoustics not in valid_acoustics:
        acoustics = SampleSet.Acoustics.WET

    site_config = SiteConfig.get_solo()
    is_tl0 = int(getattr(user, "trust_level", 0) or 0) == 0
    hold_tl0 = bool(
        is_tl0
        and not is_privileged
        and (site_config.hold_tl0_uploads_for_mod or site_config.hold_tl0_posts_for_mod)
    )

    created = SampleSet.objects.create(
        name=name,
        producer=producer or "Unknown",
        organ_builder=str(entry.get("organ_builder") or "").strip()[:160],
        location=str(entry.get("location") or "").strip()[:200],
        country=str(entry.get("country") or "").strip()[:100],
        official_url=_clean_optional_http_url(entry.get("official_url"), max_length=200),
        acoustics=acoustics,
        is_free=_parse_bool(entry.get("is_free"), default=False),
        description=str(entry.get("description") or "").strip(),
        created_by=user,
        is_pending_mod=hold_tl0,
    )
    if hold_tl0:
        ModerationItem.objects.create(
            reason=ModerationItem.Reason.TL0_HOLD,
            status=ModerationItem.Status.PENDING,
            target_type=ModerationItem.TargetType.SAMPLE_SET,
            target_id=str(created.id),
            reported_by=user,
            details=(
                f"New sample set imported by TL0 user {user.username}: "
                f"{created.name} ({created.producer})"
            ),
        )
    return created, "created", created.name


def _serialize_upload_target(request: HttpRequest, target: UploadTarget) -> dict[str, Any]:
    """Serialize an UploadTarget with an absolute URL suitable for CLI and browser extensions."""
    url = target.url
    if url.startswith("/"):
        url = request.build_absolute_uri(url)
    return {
        "method": target.method,
        "url": url,
        "headers": dict(target.headers),
        "object_key": target.object_key,
        "direct": target.direct,
    }


@import_token_required
def api_status(request: HttpRequest) -> JsonResponse:
    """GET /api/v1/import/status/ — report user quota, limits, and already-imported source IDs."""
    if request.method != "GET":
        return JsonResponse({"ok": False, "error": "Method not allowed. Use GET."}, status=405)

    user = request.import_user  # type: ignore[attr-defined]
    source = (request.GET.get("source") or DEFAULT_EXTERNAL_SOURCE).strip()[:60] or DEFAULT_EXTERNAL_SOURCE

    existing_ids = list(
        Recording.objects.filter(
            uploader=user,
            external_source=source,
            deleted_at__isnull=True,
            status__in=(
                Recording.STATUS_PUBLISHED,
                Recording.STATUS_PROCESSING,
                Recording.STATUS_PENDING_MOD,
            ),
        )
        .exclude(external_source_id="")
        .values_list("external_source_id", flat=True)
    )

    owned_sample_sets_count = user.owned_sample_sets.filter(deleted_at__isnull=True).count()
    cfg = SiteConfig.get_solo()

    return JsonResponse(
        {
            "ok": True,
            "user": {
                "username": user.username,
                "email": user.email,
                "remaining_quota_bytes": int(user.remaining_quota_bytes),
                "storage_quota_bytes": int(user.storage_quota_bytes),
            },
            "max_upload_mb": int(cfg.max_upload_mb),
            "source": source,
            "existing_ids": existing_ids,
            "imported_count": len(existing_ids),
            "owned_sample_sets_count": owned_sample_sets_count,
        }
    )


@import_token_required
def api_import_profile(request: HttpRequest) -> JsonResponse:
    """POST /api/v1/import/profile/ — import musician profile fields and owned sample sets."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Method not allowed. Use POST."}, status=405)

    data, err = _parse_json_body(request)
    if data is None:
        return JsonResponse({"ok": False, "error": err}, status=400)

    user = request.import_user  # type: ignore[attr-defined]
    overwrite = _parse_bool(data.get("overwrite"), default=False)
    create_missing = _parse_bool(data.get("create_missing_sample_sets"), default=True)

    incoming_profile = {
        "bio": str(data.get("bio") or "").strip(),
        "location": str(data.get("location") or "").strip()[:120],
        "vpo_setup": str(data.get("vpo_setup") or "").strip(),
        "website_url": _clean_optional_http_url(data.get("website_url"), max_length=200),
        "youtube_url": _clean_optional_http_url(data.get("youtube_url"), max_length=200),
    }

    updated_fields: list[str] = []
    for field_name, incoming_val in incoming_profile.items():
        if not incoming_val:
            continue
        current_val = (getattr(user, field_name, "") or "").strip()
        if overwrite or not current_val:
            setattr(user, field_name, incoming_val)
            updated_fields.append(field_name)

    raw_sample_sets = data.get("owned_sample_sets")
    if not isinstance(raw_sample_sets, list):
        raw_sample_sets = []
    if len(raw_sample_sets) > MAX_IMPORT_SAMPLE_SETS:
        return JsonResponse(
            {
                "ok": False,
                "error": f"Too many owned_sample_sets entries (maximum {MAX_IMPORT_SAMPLE_SETS} per request).",
            },
            status=400,
        )

    matched_names: list[str] = []
    created_names: list[str] = []
    unmatched_names: list[str] = []
    resolved_sets: list[SampleSet] = []

    with transaction.atomic():
        for item in raw_sample_sets:
            ss, outcome, label = _resolve_or_create_sample_set(
                item,
                user,
                create_missing=create_missing,
            )
            if outcome == "matched" and ss is not None:
                matched_names.append(label)
                resolved_sets.append(ss)
            elif outcome == "created" and ss is not None:
                created_names.append(label)
                resolved_sets.append(ss)
            elif outcome == "unmatched" and label:
                unmatched_names.append(label)

        if resolved_sets:
            user.owned_sample_sets.add(*resolved_sets)

        all_owned_ids = [
            str(pk)
            for pk in user.owned_sample_sets.filter(deleted_at__isnull=True).values_list(
                "pk", flat=True
            )
        ]
        user.owned_sample_set_ids = all_owned_ids
        save_fields = list(dict.fromkeys([*updated_fields, "owned_sample_set_ids"]))
        user.save(update_fields=save_fields)

    AuditLog.record(
        actor=user,
        action="importer.profile_migrated",
        target_type="user",
        target_id=str(user.pk),
        summary=(
            f"Migrated profile for {user.username}: "
            f"{len(updated_fields)} profile fields updated, "
            f"{len(matched_names)} sample sets matched, {len(created_names)} created."
        ),
        metadata={
            "updated_fields": updated_fields,
            "matched_count": len(matched_names),
            "created_count": len(created_names),
            "unmatched_count": len(unmatched_names),
            "owned_total": len(all_owned_ids),
            "overwrite": overwrite,
        },
        request=request,
    )

    return JsonResponse(
        {
            "ok": True,
            "matched": matched_names,
            "created": created_names,
            "unmatched": unmatched_names,
            "owned_total": len(all_owned_ids),
        }
    )


@import_token_required
def api_import_recording_init(request: HttpRequest) -> JsonResponse:
    """POST /api/v1/import/recordings/init/ — idempotently initialize a migrated recording upload."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Method not allowed. Use POST."}, status=405)

    data, err = _parse_json_body(request)
    if data is None:
        return JsonResponse({"ok": False, "error": err}, status=400)

    user = request.import_user  # type: ignore[attr-defined]

    external_source = (
        str(data.get("external_source") or DEFAULT_EXTERNAL_SOURCE).strip()[:60]
        or DEFAULT_EXTERNAL_SOURCE
    )
    external_source_id = str(data.get("external_source_id") or "").strip()[:120]
    if not external_source_id:
        return JsonResponse(
            {"ok": False, "error": "external_source_id is required."},
            status=400,
        )

    if not _parse_bool(data.get("rights_confirmed"), default=False):
        return JsonResponse(
            {
                "ok": False,
                "error": "rights_confirmed must be true to import a recording.",
            },
            status=400,
        )

    title = str(data.get("title") or "").strip()
    if not title:
        return JsonResponse({"ok": False, "error": "title is required."}, status=400)
    if len(title) > 250:
        title = title[:250]

    # Idempotency check before validating file size / quota
    existing = Recording.objects.filter(
        uploader=user,
        external_source=external_source,
        external_source_id=external_source_id,
        deleted_at__isnull=True,
    ).first()

    if existing is not None and existing.status in (
        Recording.STATUS_PUBLISHED,
        Recording.STATUS_PROCESSING,
        Recording.STATUS_PENDING_MOD,
    ):
        return JsonResponse(
            {
                "ok": True,
                "already_exists": True,
                "recording_id": str(existing.id),
                "status": existing.status,
            },
            status=200,
        )

    # Validate audio metadata
    audio_filename = str(data.get("audio_filename") or "").strip()
    audio_ext = Path(audio_filename).suffix.lower()
    if not audio_filename or audio_ext not in ALLOWED_IMPORT_AUDIO_EXTENSIONS:
        return JsonResponse(
            {
                "ok": False,
                "error": (
                    "Unsupported or missing audio_filename. Allowed extensions: "
                    + ", ".join(sorted(ALLOWED_IMPORT_AUDIO_EXTENSIONS))
                ),
            },
            status=400,
        )

    try:
        audio_size_bytes = int(data.get("audio_size_bytes") or 0)
    except (ValueError, TypeError):
        audio_size_bytes = 0
    if audio_size_bytes <= 0:
        return JsonResponse(
            {"ok": False, "error": "audio_size_bytes must be a positive integer."},
            status=400,
        )

    cfg = SiteConfig.get_solo()
    max_upload_bytes = int(cfg.max_upload_mb) * 1024 * 1024
    if audio_size_bytes > max_upload_bytes:
        return JsonResponse(
            {
                "ok": False,
                "error": f"Audio file exceeds maximum upload size ({cfg.max_upload_mb} MB).",
            },
            status=413,
        )

    # Validate optional MIDI metadata
    midi_filename = str(data.get("midi_filename") or "").strip()
    midi_size_bytes = 0
    if midi_filename:
        midi_ext = Path(midi_filename).suffix.lower()
        if midi_ext not in ALLOWED_MIDI_EXTENSIONS:
            return JsonResponse(
                {"ok": False, "error": "midi_filename must end with .mid or .midi."},
                status=400,
            )
        if data.get("midi_size_bytes") is not None and data.get("midi_size_bytes") != "":
            try:
                midi_size_bytes = int(data.get("midi_size_bytes"))
            except (ValueError, TypeError):
                return JsonResponse(
                    {"ok": False, "error": "midi_size_bytes must be an integer."},
                    status=400,
                )
            if midi_size_bytes <= 0:
                return JsonResponse(
                    {"ok": False, "error": "midi_size_bytes must be positive when provided."},
                    status=400,
                )
            if midi_size_bytes > MAX_MIDI_BYTES:
                return JsonResponse(
                    {"ok": False, "error": "MIDI attachment exceeds maximum size (5 MB)."},
                    status=413,
                )

    total_upload_bytes = audio_size_bytes + midi_size_bytes
    is_admin = bool(getattr(user, "is_site_admin", False) or user.is_superuser)
    target_max_bytes = max_upload_bytes
    if not is_admin:
        remaining = int(getattr(user, "remaining_quota_bytes", 0) or 0)
        if total_upload_bytes > remaining:
            return JsonResponse(
                {"ok": False, "error": "Upload exceeds your remaining storage quota."},
                status=413,
            )
        target_max_bytes = min(max_upload_bytes, max(1, remaining - midi_size_bytes))

    # Resolve catalog entities
    composer_name = str(data.get("composer_name") or "").strip()
    composer = Composer.objects.filter(name__iexact=composer_name).first() if composer_name else None
    composer_freetext = "" if composer is not None else composer_name[:200]

    period_name = str(data.get("period_genre_name") or "").strip()
    period_genre = (
        PeriodGenre.objects.filter(name__iexact=period_name).first() if period_name else None
    )
    period_genre_freetext = "" if period_genre is not None else period_name[:120]

    season_name = str(data.get("liturgical_season_name") or "").strip()
    liturgical_season = (
        LiturgicalSeason.objects.filter(name__iexact=season_name).first() if season_name else None
    )
    liturgical_season_freetext = "" if liturgical_season is not None else season_name[:120]

    vpo_name = str(data.get("vpo_software_name") or "").strip()
    vpo_software = None
    if vpo_name:
        vpo_software = VPOSoftware.objects.filter(name__iexact=vpo_name).first()
        if vpo_software is None:
            vpo_slug = slugify(vpo_name)[:140]
            if vpo_slug:
                vpo_software = VPOSoftware.objects.filter(slug__iexact=vpo_slug).first()

    valid_acoustics = {code for code, _ in Recording.ACOUSTICS_CHOICES}
    acoustics = str(data.get("acoustics") or "").strip().lower()
    if acoustics not in valid_acoustics:
        acoustics = ""

    valid_licenses = {code for code, _ in Recording.LICENSE_CHOICES}
    license_val = str(data.get("license") or Recording.LICENSE_ALL_RIGHTS).strip()
    if license_val not in valid_licenses:
        license_val = Recording.LICENSE_ALL_RIGHTS

    raw_tags = data.get("tags")
    if isinstance(raw_tags, list):
        tags_str = ", ".join(str(t).strip() for t in raw_tags if str(t).strip())[:300]
    else:
        tags_str = str(raw_tags or "").strip()[:300]

    published_at = _parse_original_published_at(data.get("original_published_at"))
    create_missing_sets = _parse_bool(data.get("create_missing_sample_sets"), default=True)
    raw_sample_sets = data.get("sample_sets")
    if isinstance(raw_sample_sets, str) and raw_sample_sets.strip():
        sample_set_inputs: list[Any] = [raw_sample_sets.strip()]
    elif isinstance(raw_sample_sets, list):
        sample_set_inputs = raw_sample_sets
    else:
        sample_set_inputs = []
    if len(sample_set_inputs) > MAX_IMPORT_SAMPLE_SETS:
        return JsonResponse(
            {
                "ok": False,
                "error": f"Too many sample_sets entries (maximum {MAX_IMPORT_SAMPLE_SETS} per request).",
            },
            status=400,
        )

    rec_fields = {
        "title": title,
        "composer": composer,
        "composer_freetext": composer_freetext,
        "catalogue_number": str(data.get("catalogue_number") or "").strip()[:80],
        "period_genre": period_genre,
        "period_genre_freetext": period_genre_freetext,
        "liturgical_season": liturgical_season,
        "liturgical_season_freetext": liturgical_season_freetext,
        "vpo_software": vpo_software,
        "vpo_software_version": str(data.get("vpo_software_version") or "").strip()[:60],
        "acoustics": acoustics,
        "is_live_performance": _parse_bool(data.get("is_live_performance"), default=True),
        "registration_notes": str(data.get("registration_notes") or "").strip(),
        "description": str(data.get("description") or "").strip(),
        "tags": tags_str,
        "score_url": _clean_optional_http_url(data.get("score_url"), max_length=200),
        "youtube_url": _clean_optional_http_url(data.get("youtube_url"), max_length=200),
        "allow_download": _parse_bool(data.get("allow_download"), default=True),
        "license": license_val,
        "rights_confirmed": True,
        "status": Recording.STATUS_UPLOADING,
        "published_at": published_at,
        "suppress_auto_forum_topic": _parse_bool(
            data.get("suppress_auto_forum_topic"), default=True
        ),
    }

    with transaction.atomic():
        resolved_sample_sets: list[SampleSet] = []
        for ss_item in sample_set_inputs:
            ss, _outcome, _label = _resolve_or_create_sample_set(
                ss_item,
                user,
                create_missing=create_missing_sets,
            )
            if ss is not None:
                resolved_sample_sets.append(ss)

        if existing is not None:
            for field_name, field_val in rec_fields.items():
                setattr(existing, field_name, field_val)
            existing.save()
            recording = existing
        else:
            # Release unique external_source key if a soft-deleted copy exists
            Recording.objects.filter(
                uploader=user,
                external_source=external_source,
                external_source_id=external_source_id,
                deleted_at__isnull=False,
            ).update(external_source="", external_source_id="")

            recording = Recording.objects.create(
                uploader=user,
                external_source=external_source,
                external_source_id=external_source_id,
                **rec_fields,
            )

        recording.sample_sets.set(resolved_sample_sets)

    hot_storage = get_hot_storage()
    audio_content_type = _audio_mime_for_extension(audio_ext)
    audio_key = f"uploads/tmp/{recording.id}/raw{audio_ext}"
    try:
        audio_target = hot_storage.create_upload_target(
            key=audio_key,
            content_type=audio_content_type,
            max_bytes=target_max_bytes,
            ttl=1800,
        )

        midi_upload_payload: dict[str, Any] | None = None
        if midi_filename:
            midi_key = f"recordings/{recording.id}/attachment.mid"
            midi_target = hot_storage.create_upload_target(
                key=midi_key,
                content_type="audio/midi",
                max_bytes=MAX_MIDI_BYTES,
                ttl=1800,
            )
            midi_upload_payload = _serialize_upload_target(request, midi_target)
    except (StorageError, OSError):
        logger.exception("Storage error creating upload target for imported recording %s", recording.id)
        return JsonResponse(
            {"ok": False, "error": "Storage service temporarily unavailable. Please retry."},
            status=503,
        )

    return JsonResponse(
        {
            "ok": True,
            "already_exists": False,
            "recording_id": str(recording.id),
            "audio_upload": _serialize_upload_target(request, audio_target),
            "midi_upload": midi_upload_payload,
        },
        status=201,
    )


@import_token_required
def api_import_recording_complete(request: HttpRequest, pk) -> JsonResponse:
    """POST /api/v1/import/recordings/<uuid:pk>/complete/ — verify uploaded bytes & enqueue transcode."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Method not allowed. Use POST."}, status=405)

    data, err = _parse_json_body(request)
    if data is None:
        return JsonResponse({"ok": False, "error": err}, status=400)

    user = request.import_user  # type: ignore[attr-defined]

    raw_audio_key = str(
        data.get("audio_object_key") or data.get("object_key") or ""
    ).strip()
    try:
        audio_object_key = sanitize_object_key(raw_audio_key)
    except InvalidKeyError:
        return JsonResponse(
            {"ok": False, "error": "Invalid or missing audio_object_key."},
            status=400,
        )

    audio_ext = Path(audio_object_key).suffix.lower()
    if audio_ext not in ALLOWED_IMPORT_AUDIO_EXTENSIONS:
        return JsonResponse(
            {"ok": False, "error": "Unsupported audio file extension."},
            status=400,
        )

    raw_midi_key = str(data.get("midi_object_key") or "").strip()
    midi_object_key = ""
    if raw_midi_key:
        try:
            midi_object_key = sanitize_object_key(raw_midi_key)
        except InvalidKeyError:
            return JsonResponse({"ok": False, "error": "Invalid midi_object_key."}, status=400)

    hot_storage = get_hot_storage()
    cfg = SiteConfig.get_solo()
    max_upload_bytes = int(cfg.max_upload_mb) * 1024 * 1024
    original_audio_filename = Path(
        str(
            data.get("audio_filename")
            or data.get("original_filename")
            or audio_object_key
        ).strip()
    ).name[:255]
    audio_mime = _audio_mime_for_extension(audio_ext)

    # Lightweight read-only pre-check before performing any remote storage I/O
    rec_meta = (
        Recording.objects.filter(
            pk=pk,
            uploader=user,
            deleted_at__isnull=True,
        )
        .values("id", "status")
        .first()
    )
    if rec_meta is None:
        return JsonResponse({"ok": False, "error": "Recording not found."}, status=404)

    if rec_meta["status"] not in (Recording.STATUS_UPLOADING, Recording.STATUS_FAILED):
        return JsonResponse(
            {
                "ok": False,
                "error": f"Recording is already in '{rec_meta['status']}' state.",
            },
            status=400,
        )

    expected_audio_prefix = f"uploads/tmp/{rec_meta['id']}/raw"
    if not audio_object_key.startswith(expected_audio_prefix):
        return JsonResponse(
            {"ok": False, "error": "audio_object_key does not match this recording."},
            status=400,
        )

    if midi_object_key:
        expected_midi_prefix = f"recordings/{rec_meta['id']}/"
        if not midi_object_key.startswith(expected_midi_prefix):
            return JsonResponse(
                {"ok": False, "error": "midi_object_key does not match this recording."},
                status=400,
            )

    # Perform all remote storage I/O (HEAD + MIDI header verification) BEFORE acquiring DB row locks
    try:
        audio_meta = hot_storage.head(audio_object_key)
    except (StorageError, OSError):
        logger.exception("Storage error verifying imported audio object %s", audio_object_key)
        return JsonResponse(
            {"ok": False, "error": "Storage service temporarily unavailable. Please retry."},
            status=503,
        )
    if audio_meta is None or audio_meta.size_bytes <= 0:
        return JsonResponse(
            {
                "ok": False,
                "error": "Uploaded audio file was not found in storage. Please upload before completing.",
            },
            status=400,
        )

    if audio_meta.size_bytes > max_upload_bytes:
        try:
            hot_storage.delete(audio_object_key)
        except Exception:  # noqa: BLE001
            logger.exception("Failed deleting oversized imported raw object %s", audio_object_key)
        return JsonResponse(
            {
                "ok": False,
                "error": f"Uploaded audio exceeds maximum size ({cfg.max_upload_mb} MB).",
            },
            status=413,
        )

    midi_meta = None
    if midi_object_key:
        try:
            midi_meta = hot_storage.head(midi_object_key)
        except (StorageError, OSError):
            logger.exception("Storage error verifying imported MIDI object %s", midi_object_key)
            return JsonResponse(
                {"ok": False, "error": "Storage service temporarily unavailable. Please retry."},
                status=503,
            )
        if midi_meta is None or midi_meta.size_bytes <= 0:
            return JsonResponse(
                {"ok": False, "error": "Uploaded MIDI file was not found in storage."},
                status=400,
            )
        if midi_meta.size_bytes > MAX_MIDI_BYTES:
            try:
                hot_storage.delete(midi_object_key)
            except Exception:  # noqa: BLE001
                logger.exception("Failed deleting oversized MIDI object %s", midi_object_key)
            return JsonResponse(
                {"ok": False, "error": "Uploaded MIDI exceeds maximum size (5 MB)."},
                status=413,
            )
        try:
            midi_valid = _verify_midi_magic(hot_storage, midi_object_key)
        except (StorageError, OSError):
            logger.exception("Storage error reading MIDI header for %s", midi_object_key)
            return JsonResponse(
                {"ok": False, "error": "Storage service temporarily unavailable. Please retry."},
                status=503,
            )
        if not midi_valid:
            try:
                hot_storage.delete(midi_object_key)
            except Exception:  # noqa: BLE001
                logger.exception("Failed deleting invalid MIDI object %s", midi_object_key)
            return JsonResponse(
                {"ok": False, "error": "Uploaded MIDI file does not have a valid MThd header."},
                status=400,
            )

    total_bytes = audio_meta.size_bytes + (midi_meta.size_bytes if midi_meta else 0)
    quota_exceeded = False
    User = get_user_model()
    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        recording = (
            Recording.objects.select_for_update()
            .filter(
                pk=pk,
                uploader=locked_user,
                deleted_at__isnull=True,
            )
            .first()
        )
        if recording is None:
            return JsonResponse({"ok": False, "error": "Recording not found."}, status=404)

        if recording.status not in (Recording.STATUS_UPLOADING, Recording.STATUS_FAILED):
            return JsonResponse(
                {
                    "ok": False,
                    "error": f"Recording is already in '{recording.status}' state.",
                },
                status=400,
            )

        if not getattr(locked_user, "is_site_admin", False) and not locked_user.is_superuser:
            remaining = int(getattr(locked_user, "remaining_quota_bytes", 0) or 0)
            if total_bytes > remaining:
                quota_exceeded = True

        if not quota_exceeded:
            raw_asset = MediaAsset.objects.create(
                recording=recording,
                role=MediaAsset.ROLE_RAW,
                storage_tier=MediaAsset.TIER_HOT,
                storage_backend=hot_storage.backend_name,
                object_key=audio_meta.key,
                original_filename=original_audio_filename,
                mime_type=audio_mime,
                size_bytes=audio_meta.size_bytes,
            )

            if midi_meta is not None:
                midi_original_name = Path(
                    str(data.get("midi_filename") or midi_meta.key).strip()
                ).name[:255]
                MediaAsset.objects.create(
                    recording=recording,
                    role=MediaAsset.ROLE_MIDI,
                    storage_tier=MediaAsset.TIER_HOT,
                    storage_backend=hot_storage.backend_name,
                    object_key=midi_meta.key,
                    original_filename=midi_original_name,
                    mime_type="audio/midi",
                    size_bytes=midi_meta.size_bytes,
                )

            recording.status = Recording.STATUS_PROCESSING
            recording.save(update_fields=["status"])

            User.objects.filter(pk=locked_user.pk).update(
                storage_used_bytes=F("storage_used_bytes") + total_bytes
            )

            job = TranscodeJob.objects.create(
                recording=recording,
                job_type=TranscodeJob.JOB_TRANSCODE,
                status=TranscodeJob.STATUS_QUEUED,
                priority=TranscodeJob.PRIORITY_BULK_IMPORT,
                payload={"raw_asset_id": str(raw_asset.id), "imported": True},
            )

    if quota_exceeded:
        try:
            hot_storage.delete(audio_object_key)
        except Exception:  # noqa: BLE001
            logger.exception("Failed deleting over-quota imported object %s", audio_object_key)
        if midi_meta is not None and midi_object_key:
            try:
                hot_storage.delete(midi_object_key)
            except Exception:  # noqa: BLE001
                logger.exception("Failed deleting over-quota MIDI object %s", midi_object_key)
        return JsonResponse(
            {"ok": False, "error": "Uploaded file exceeds your remaining storage quota."},
            status=413,
        )

    AuditLog.record(
        actor=user,
        action="importer.recording_queued",
        target_type="recording",
        target_id=str(recording.id),
        summary=(
            f"Queued imported recording '{recording.title}' "
            f"({recording.external_source}:{recording.external_source_id}, {audio_meta.size_bytes} bytes)."
        ),
        metadata={
            "recording_id": str(recording.id),
            "job_id": str(job.id),
            "external_source": recording.external_source,
            "external_source_id": recording.external_source_id,
            "size_bytes": audio_meta.size_bytes,
            "has_midi": midi_meta is not None,
            "backend": hot_storage.backend_name,
        },
        request=request,
    )

    return JsonResponse(
        {
            "ok": True,
            "recording_id": str(recording.id),
            "job_id": str(job.id),
            "status": "processing",
        },
        status=200,
    )


@import_token_required
def api_import_playlist(request: HttpRequest) -> JsonResponse:
    """POST /api/v1/import/playlists/ — idempotently import a user's legacy playlist and ordered tracks."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Method not allowed."}, status=405)

    data, err = _parse_json_body(request)
    if err:
        return JsonResponse({"ok": False, "error": err}, status=400)

    from apps.recordings.models import Playlist, PlaylistItem

    user = request.import_user  # type: ignore[attr-defined]
    external_source = (
        str(data.get("external_source") or DEFAULT_EXTERNAL_SOURCE).strip()[:60]
        or DEFAULT_EXTERNAL_SOURCE
    )
    external_source_id = str(data.get("external_source_id") or "").strip()[:120]
    title = str(data.get("title") or "").strip()[:250]
    description = str(data.get("description") or "").strip()
    is_public = _parse_bool(data.get("is_public"), default=True)

    if not title:
        return JsonResponse({"ok": False, "error": "Playlist title is required."}, status=400)

    raw_ids = data.get("recording_external_ids")
    if not isinstance(raw_ids, list):
        raw_ids = []
    if len(raw_ids) > MAX_IMPORT_PLAYLIST_ITEMS:
        return JsonResponse(
            {
                "ok": False,
                "error": f"Too many recording_external_ids entries (maximum {MAX_IMPORT_PLAYLIST_ITEMS} per request).",
            },
            status=400,
        )
    ordered_ext_ids: list[str] = []
    seen_ext: set[str] = set()
    for item in raw_ids:
        ext_id = str(item or "").strip()
        if ext_id and ext_id not in seen_ext:
            seen_ext.add(ext_id)
            ordered_ext_ids.append(ext_id)

    with transaction.atomic():
        playlist = None
        if external_source_id:
            playlist = Playlist.objects.filter(
                owner=user,
                external_source=external_source,
                external_source_id=external_source_id,
                deleted_at__isnull=True,
            ).first()
        if playlist is None:
            playlist = Playlist.objects.create(
                owner=user,
                title=title,
                description=description,
                is_public=is_public,
                external_source=external_source if external_source_id else "",
                external_source_id=external_source_id,
            )
            created = True
        else:
            playlist.title = title
            if description:
                playlist.description = description
            playlist.is_public = is_public
            playlist.save(update_fields=["title", "description", "is_public"])
            created = False

        # Resolve any matching recordings already imported for this user (or published on the site)
        rec_map: dict[str, Recording] = {}
        if ordered_ext_ids:
            # Prefer user's own imported recordings first, then any published recording with matching legacy ID
            for rec in Recording.objects.filter(
                Q(uploader=user) | Q(status=Recording.STATUS_PUBLISHED),
                external_source=external_source,
                external_source_id__in=ordered_ext_ids,
                deleted_at__isnull=True,
            ).order_by("-published_at"):
                if rec.uploader_id == user.id or rec.external_source_id not in rec_map:
                    rec_map[rec.external_source_id] = rec

        linked_ids: list[str] = []
        missing_ids: list[str] = []
        if ordered_ext_ids:
            PlaylistItem.objects.filter(playlist=playlist).delete()
            pos = 1
            for ext_id in ordered_ext_ids:
                rec = rec_map.get(ext_id)
                if rec is not None:
                    PlaylistItem.objects.create(playlist=playlist, recording=rec, position=pos)
                    linked_ids.append(ext_id)
                    pos += 1
                else:
                    missing_ids.append(ext_id)

    AuditLog.record(
        actor=user,
        action="importer.playlist_migrated",
        target_type="playlist",
        target_id=str(playlist.id),
        summary=(
            f"Imported playlist '{playlist.title}' ({external_source}:{external_source_id or 'none'}): "
            f"{len(linked_ids)} linked, {len(missing_ids)} not yet imported."
        ),
        metadata={
            "playlist_id": str(playlist.id),
            "created": created,
            "linked_count": len(linked_ids),
            "missing_count": len(missing_ids),
        },
        request=request,
    )

    return JsonResponse(
        {
            "ok": True,
            "playlist_id": str(playlist.id),
            "created": created,
            "title": playlist.title,
            "linked_external_ids": linked_ids,
            "missing_external_ids": missing_ids,
        },
        status=201 if created else 200,
    )
