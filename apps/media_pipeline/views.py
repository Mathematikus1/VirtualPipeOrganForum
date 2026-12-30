"""HTTP views for local streamed uploads, Range-aware audio streaming, and live job status."""
from __future__ import annotations

import logging
import mimetypes
import re
import uuid
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

from django.apps import apps as django_apps
from django.core.signing import BadSignature, SignatureExpired
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from apps.core.antispam import check_rate_limit, get_client_ip
from apps.core.context_processors import user_is_moderator
from apps.media_pipeline.models import MediaAsset, TranscodeJob
from apps.media_pipeline.storage import (
    CHUNK_SIZE,
    IMMUTABLE_CACHE_CONTROL,
    InvalidKeyError,
    LocalStorage,
    UploadTooLargeError,
    _sanitize_download_filename,
    get_hot_storage,
    sanitize_object_key,
    verify_local_upload_token,
)
from apps.media_pipeline.worker import _get_recording_uploader, get_site_config

logger = logging.getLogger(__name__)

_RANGE_HEADER_RE = re.compile(r"^bytes=(\d{0,18})-(\d{0,18})$", re.IGNORECASE)
_RECORDING_KEY_UUID_RE = re.compile(r"^(?:recordings|uploads/tmp)/([0-9a-fA-F-]{32,36})(?:/|$)")
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
_CONTROL_OR_SLASH_RE = re.compile(r"[\x00-\x1f\x7f/\\]+")
_TIMESTAMP_PREFIX_RE = re.compile(r"^\[[^\]]+\]\s*")

SAFE_INLINE_MIMES = frozenset(
    {
        "audio/webm",
        "audio/mp4",
        "audio/mpeg",
        "audio/ogg",
        "audio/flac",
        "audio/wav",
        "audio/x-wav",
        "image/jpeg",
        "image/png",
        "image/webp",
    }
)

PUBLIC_STREAMABLE_ROLES = frozenset(
    {
        MediaAsset.ROLE_STREAM_OPUS,
        MediaAsset.ROLE_STREAM_AAC,
        MediaAsset.ROLE_MIDI,
        MediaAsset.ROLE_COVER,
    }
)

_SAFE_OWNER_ERROR_PREFIXES = (
    "Rejected silent",
    "Invalid audio",
)


class _DjangoRequestStream:
    """Thin BinaryIO adapter around HttpRequest.read() so large uploads stream in chunks."""

    def __init__(self, request: HttpRequest) -> None:
        self._request = request

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._request.read()
        return self._request.read(size)


def _iter_file_range(path: Path, start: int, length: int, chunk_size: int = CHUNK_SIZE) -> Iterator[bytes]:
    """Stream a byte range from disk in constant-memory chunks."""
    remaining = length
    try:
        with path.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                to_read = min(chunk_size, remaining)
                data = fh.read(to_read)
                if not data:
                    break
                remaining -= len(data)
                yield data
    except OSError as exc:
        logger.warning("Interrupted media stream for %s: %s", path.name, exc)
        return


def _apply_media_security_headers(response: HttpResponse) -> HttpResponse:
    """Attach mandatory sandboxing and anti-sniffing headers to local media responses."""
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _build_safe_content_disposition(asset: MediaAsset) -> str:
    """Build an RFC 5987 Content-Disposition header derived strictly from server-side metadata."""
    canonical_ext = Path(asset.object_key or "").suffix.lower()
    if not _SAFE_EXT_RE.match(canonical_ext):
        canonical_ext = ""

    rec = asset.recording
    raw_stem = (
        getattr(rec, "slug", "")
        or getattr(rec, "title", "")
        or str(asset.recording_id or "")
        or "download"
    ).strip()
    raw_stem = _CONTROL_OR_SLASH_RE.sub("_", raw_stem).strip(" .")
    if not raw_stem:
        raw_stem = "download"

    max_stem_len = max(1, 120 - len(canonical_ext))
    utf8_stem = raw_stem[:max_stem_len].rstrip(" .") or "download"
    utf8_filename = f"{utf8_stem}{canonical_ext}"

    ascii_stem = _sanitize_download_filename(utf8_stem)[:max_stem_len].rstrip(" .") or "download"
    ascii_filename = f"{ascii_stem}{canonical_ext}"
    quoted_utf8 = quote(utf8_filename, safe="")
    return f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{quoted_utf8}'


def sanitize_job_error_for_owner(raw_error: str) -> str:
    """Return clean user-facing validation errors to owners while hiding raw tracebacks/paths."""
    generic = "Audio processing failed. Please verify the file is a valid non-silent audio recording."
    if not raw_error or "Traceback (most recent call last):" in raw_error:
        return generic
    lines = [ln.strip() for ln in raw_error.splitlines() if ln.strip()]
    if not lines:
        return generic
    for line in (lines[-1], lines[0]):
        candidate = _TIMESTAMP_PREFIX_RE.sub("", line).strip()
        if (
            any(candidate.startswith(prefix) for prefix in _SAFE_OWNER_ERROR_PREFIXES)
            and "/" not in candidate
            and "\\" not in candidate
        ):
            return candidate[:300]
    return generic


_sanitize_job_error_for_owner = sanitize_job_error_for_owner


def _parse_range_header(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse an HTTP Range header into inclusive (start, end) byte offsets.

    Returns None when the range is syntactically invalid or unsatisfiable.
    """
    stripped = range_header.strip()
    if len(stripped) > 64:
        return None
    match = _RANGE_HEADER_RE.match(stripped)
    if not match or file_size <= 0:
        return None

    start_str, end_str = match.group(1), match.group(2)
    if not start_str and not end_str:
        return None

    try:
        if not start_str:
            # Suffix byte range: bytes=-500 (last 500 bytes)
            suffix_len = int(end_str)
            if suffix_len <= 0:
                return None
            start = max(0, file_size - suffix_len)
            end = file_size - 1
        else:
            start = int(start_str)
            end = int(end_str) if end_str else file_size - 1
            if start >= file_size:
                return None
            if end >= file_size:
                end = file_size - 1
            if end < start:
                return None
    except ValueError:
        return None

    return start, end


@csrf_exempt
@require_http_methods(["PUT"])
def local_upload_view(request: HttpRequest, token: str) -> JsonResponse:
    """Receive a token-authenticated PUT upload and stream it directly to LocalStorage."""
    client_ip = get_client_ip(request) or "unknown"
    if not check_rate_limit("local_upload", client_ip, limit=60, window_seconds=3600):
        return JsonResponse(
            {"ok": False, "error": "Upload rate limit exceeded. Please try again later."},
            status=429,
        )

    try:
        payload = verify_local_upload_token(token)
    except SignatureExpired:
        return JsonResponse({"ok": False, "error": "Upload token expired."}, status=403)
    except (BadSignature, InvalidKeyError):
        return JsonResponse({"ok": False, "error": "Invalid upload token."}, status=403)

    storage = get_hot_storage()
    if not isinstance(storage, LocalStorage):
        return JsonResponse(
            {"ok": False, "error": "Local upload endpoint is only active for LocalStorage."},
            status=400,
        )

    object_key: str = payload["key"]
    max_bytes: int = payload["max_bytes"]
    content_type: str = (
        request.headers.get("Content-Type")
        or payload.get("content_type")
        or "application/octet-stream"
    )

    # Block post-complete TOCTOU overwrites once a recording leaves uploading/failed state
    rec_match = _RECORDING_KEY_UUID_RE.match(object_key)
    if rec_match:
        recording = None
        recording_cls = None
        try:
            rec_uuid = uuid.UUID(rec_match.group(1))
            recording_cls = django_apps.get_model("recordings", "Recording")
            recording = (
                recording_cls.objects.filter(pk=rec_uuid)
                .only("id", "status", "deleted_at")
                .first()
            )
        except (ValueError, LookupError):
            recording = None
        if recording is not None and recording_cls is not None:
            allowed_statuses = (
                getattr(recording_cls, "STATUS_UPLOADING", "uploading"),
                getattr(recording_cls, "STATUS_FAILED", "failed"),
            )
            if (
                getattr(recording, "deleted_at", None) is not None
                or recording.status not in allowed_statuses
            ):
                return JsonResponse(
                    {"ok": False, "error": "Upload window is closed for this recording."},
                    status=409,
                )

    content_length_raw = request.headers.get("Content-Length")
    if content_length_raw is not None and content_length_raw != "":
        try:
            content_length = int(content_length_raw)
        except ValueError:
            return JsonResponse({"ok": False, "error": "Invalid Content-Length header."}, status=400)
        if content_length < 0:
            return JsonResponse({"ok": False, "error": "Invalid Content-Length header."}, status=400)
        if content_length > max_bytes:
            return JsonResponse(
                {"ok": False, "error": f"File exceeds maximum allowed size ({max_bytes} bytes)."},
                status=413,
            )

    try:
        meta = storage.put_stream(
            key=object_key,
            stream=_DjangoRequestStream(request),  # type: ignore[arg-type]
            content_type=content_type,
            max_bytes=max_bytes,
        )
    except UploadTooLargeError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=413)
    except InvalidKeyError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    except OSError as exc:
        logger.error("Storage I/O error during local upload for %s: %s", object_key, exc)
        return JsonResponse(
            {"ok": False, "error": "Storage temporarily unavailable. Please try again later."},
            status=503,
        )

    return JsonResponse(
        {
            "ok": True,
            "object_key": meta.key,
            "size_bytes": meta.size_bytes,
        },
        status=200,
    )


@require_http_methods(["GET", "HEAD"])
def local_stream_view(request: HttpRequest, object_key: str) -> HttpResponse:
    """Range-aware (HTTP 206) file streamer for LocalStorage with fail-closed permission checks."""
    try:
        clean_key = sanitize_object_key(object_key)
        storage = LocalStorage()
        file_path = storage.resolve_path(clean_key)
    except InvalidKeyError:
        return _apply_media_security_headers(HttpResponse("Invalid object key.", status=400))

    # Fail closed: NEVER serve unindexed files, tmp uploads, .part files, cold-tier or soft-deleted assets
    asset = (
        MediaAsset.objects.select_related("recording")
        .filter(
            object_key=clean_key,
            storage_tier=MediaAsset.TIER_HOT,
            storage_backend=MediaAsset.BACKEND_LOCAL,
            deleted_at__isnull=True,
        )
        .first()
    )
    if asset is None:
        raise Http404("Media asset not found.")

    if file_path.is_symlink() or not file_path.is_file():
        raise Http404("Media file not found.")

    download_param = request.GET.get("download")

    cfg = get_site_config()
    allow_guest_streaming = bool(getattr(cfg, "allow_guest_streaming", True)) if cfg else True
    site_allow_download = bool(getattr(cfg, "allow_download", True)) if cfg else True

    is_authenticated = bool(getattr(request, "user", None) and request.user.is_authenticated)
    is_staff = bool(is_authenticated and (request.user.is_staff or request.user.is_superuser))
    is_moderator = bool(is_authenticated and user_is_moderator(request.user))

    recording = asset.recording
    uploader = _get_recording_uploader(recording)
    is_owner = bool(is_authenticated and uploader is not None and uploader.pk == request.user.pk)
    is_privileged = is_owner or is_staff or is_moderator

    # Gate asset role: only public streamable roles may be served publicly; raw/archive restricted to owner/staff
    if asset.role not in PUBLIC_STREAMABLE_ROLES and not (is_staff or is_owner):
        return _apply_media_security_headers(HttpResponse("Forbidden.", status=403))

    # Gate recording visibility: require BOTH published status AND not soft-deleted unless privileged
    rec_status = getattr(recording, "status", None)
    rec_deleted_at = getattr(recording, "deleted_at", None)
    is_public_recording = (rec_status == "published") and (rec_deleted_at is None)
    if not is_public_recording and not is_privileged:
        return _apply_media_security_headers(HttpResponse("Forbidden.", status=403))

    # Enforce guest streaming toggle
    if not is_authenticated and not allow_guest_streaming:
        return _apply_media_security_headers(
            HttpResponse("Authentication required to stream audio.", status=403)
        )

    # Enforce download toggle (both site-wide and per-recording), including MIDI even without ?download=
    is_download_request = (download_param is not None) or (asset.role == MediaAsset.ROLE_MIDI)
    if is_download_request and not is_privileged:
        rec_allow_download = bool(getattr(recording, "allow_download", True))
        if not site_allow_download or not rec_allow_download:
            return _apply_media_security_headers(
                HttpResponse("Downloads are disabled for this recording.", status=403)
            )

    try:
        file_size = file_path.stat().st_size
    except OSError as exc:
        logger.warning("Failed to stat media file %s: %s", clean_key, exc)
        raise Http404("Media file not found.") from exc
    raw_content_type = (
        (asset.mime_type if asset.mime_type else None)
        or mimetypes.guess_type(file_path.name)[0]
        or "application/octet-stream"
    ).split(";", 1)[0].strip().lower()

    # Eliminate same-origin Stored XSS via strict inline MIME allowlist
    force_attachment = (
        asset.role in (MediaAsset.ROLE_MIDI, MediaAsset.ROLE_RAW, MediaAsset.ROLE_ARCHIVE_FLAC)
        or raw_content_type not in SAFE_INLINE_MIMES
    )
    content_type = "application/octet-stream" if force_attachment else raw_content_type

    range_header = request.META.get("HTTP_RANGE", "").strip()
    if range_header:
        parsed_range = _parse_range_header(range_header, file_size)
        if parsed_range is None:
            resp = HttpResponse(status=416)
            resp["Content-Range"] = f"bytes */{file_size}"
            resp["Accept-Ranges"] = "bytes"
            return _apply_media_security_headers(resp)
        start, end = parsed_range
        length = end - start + 1
        if request.method == "HEAD":
            response: HttpResponse = HttpResponse(status=206, content_type=content_type)
        else:
            response = StreamingHttpResponse(
                _iter_file_range(file_path, start, length),
                status=206,
                content_type=content_type,
            )
        response["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        response["Content-Length"] = str(length)
    else:
        if request.method == "HEAD":
            response = HttpResponse(status=200, content_type=content_type)
        else:
            response = StreamingHttpResponse(
                _iter_file_range(file_path, 0, file_size),
                status=200,
                content_type=content_type,
            )
        response["Content-Length"] = str(file_size)

    response["Accept-Ranges"] = "bytes"
    if asset.role in (MediaAsset.ROLE_STREAM_OPUS, MediaAsset.ROLE_STREAM_AAC) and is_public_recording:
        response["Cache-Control"] = IMMUTABLE_CACHE_CONTROL

    if download_param is not None or force_attachment:
        response["Content-Disposition"] = _build_safe_content_disposition(asset)

    return _apply_media_security_headers(response)


@require_http_methods(["GET"])
def job_status_view(request: HttpRequest, recording_id) -> JsonResponse:
    """Return JSON transcode & cold-archive status for live upload progress polling."""
    recording = None
    try:
        recording_cls = django_apps.get_model("recordings", "Recording")
        recording = recording_cls.objects.filter(pk=recording_id).first()
    except LookupError:
        recording = None

    latest_job = (
        TranscodeJob.objects.filter(recording_id=recording_id)
        .order_by("-created_at")
        .first()
    )

    if recording is None and latest_job is None:
        raise Http404("Recording or job not found.")

    is_authenticated = bool(getattr(request, "user", None) and request.user.is_authenticated)
    is_staff = bool(is_authenticated and (request.user.is_staff or request.user.is_superuser))
    is_moderator = bool(is_authenticated and user_is_moderator(request.user))
    uploader = _get_recording_uploader(recording) if recording is not None else None
    is_owner = bool(is_authenticated and uploader is not None and uploader.pk == request.user.pk)

    is_public_recording = bool(
        recording is not None
        and getattr(recording, "status", None) == "published"
        and getattr(recording, "deleted_at", None) is None
    )

    if not (is_owner or is_staff or is_moderator or is_public_recording):
        raise Http404("Recording or job not found.")

    archive_verified = MediaAsset.objects.filter(
        recording_id=recording_id,
        role=MediaAsset.ROLE_ARCHIVE_FLAC,
        archive_verified=True,
        deleted_at__isnull=True,
    ).exists()

    raw_error = (latest_job.error_log or "").strip() if latest_job else ""
    if not raw_error:
        error_log = ""
    elif is_staff:
        error_log = raw_error
    elif is_owner or is_moderator:
        error_log = _sanitize_job_error_for_owner(raw_error)
    else:
        error_log = "Audio processing failed."

    return JsonResponse(
        {
            "recording_status": getattr(recording, "status", None),
            "job_status": latest_job.status if latest_job else None,
            "attempts": latest_job.attempts if latest_job else 0,
            "error_log": error_log,
            "archive_verified": archive_verified,
        }
    )
