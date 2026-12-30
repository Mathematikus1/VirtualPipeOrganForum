"""Stdlib HTTP clients and resumable checkpoint state for Contrebombarde migration.

- ``LegacySiteClient``: reads Netscape ``cookies.txt``, enforces polite rate
  limiting and strict logged-in user ownership checks, and streams audio/MIDI
  files to disk.
- ``NewSiteImportClient``: authenticates via Personal Import Token against
  Contrebombarde Next ``/api/v1/import/*`` and streams binaries directly to
  signed local or presigned S3/R2 ``UploadTarget`` URLs.
- ``MigrationState``: atomic JSON checkpoint file so interrupted runs resume
  cleanly without re-uploading completed recordings.
"""
from __future__ import annotations

import email.message
import http.cookiejar
import io
import json
import mimetypes
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .parser import ContrebombardeParser, _match_profile_url

DEFAULT_USER_AGENT = (
    "ContrebombardeMigrate/0.1 (+https://contrebombarde.org; personal-data-migration)"
)


class MigrationError(Exception):
    """Base error for migration failures."""


class AuthError(MigrationError):
    """Raised when legacy cookies or target import token are invalid/expired."""


class OwnershipError(MigrationError):
    """Raised when attempting to migrate a profile or recording not owned by the user."""


class ImportAPIError(MigrationError):
    """Raised when Contrebombarde Next Import API returns an HTTP error."""

    def __init__(self, status_code: int, message: str, payload: Any = None) -> None:
        self.status_code = status_code
        self.payload = payload
        super().__init__(f"Import API HTTP {status_code}: {message}")


def _load_mozilla_cookie_jar(cookies_path: Path) -> http.cookiejar.MozillaCookieJar:
    """Load a Netscape ``cookies.txt`` cleanly, handling ``#HttpOnly_`` and comments.

    Standard ``MozillaCookieJar`` treats ``#HttpOnly_`` lines (exported by Chrome
    and Firefox extensions) as comments and silently drops session cookies. This
    helper strips only the ``#HttpOnly_`` prefix while ignoring genuine comment
    lines, blank lines, and expired cookies cleanly.
    """
    if not cookies_path.is_file():
        raise AuthError(f"Cookies file not found: {cookies_path}")

    raw_text = cookies_path.read_text(encoding="utf-8", errors="replace")
    cleaned_lines: list[str] = []
    has_magic = False

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# Netscape HTTP Cookie File") or stripped.startswith(
            "# HTTP Cookie File"
        ):
            has_magic = True
            cleaned_lines.append(line)
            continue
        if stripped.startswith("#HttpOnly_"):
            # Preserve the cookie row without the #HttpOnly_ prefix
            line = stripped[len("#HttpOnly_") :]
        elif stripped.startswith("#"):
            continue
        # Only keep well-formed 7-column Netscape rows
        parts = line.split("\t")
        if len(parts) >= 7:
            # Browsers export session cookies with expiry "0"; MozillaCookieJar
            # treats "0" as expired (1970) unless normalized to empty string "".
            if parts[4].strip() == "0":
                parts[4] = ""
                line = "\t".join(parts)
            cleaned_lines.append(line)

    if not has_magic:
        cleaned_lines.insert(0, "# Netscape HTTP Cookie File")

    jar = http.cookiejar.MozillaCookieJar()
    buf = io.StringIO("\n".join(cleaned_lines) + "\n")
    try:
        # ignore_discard=True preserves session cookies (expiry == 0);
        # ignore_expires=False cleanly skips cookies whose expiration timestamp has passed.
        jar._really_load(buf, str(cookies_path), ignore_discard=True, ignore_expires=False)  # type: ignore[attr-defined]
    except Exception as exc:
        raise AuthError(f"Failed to parse Netscape cookies file {cookies_path}: {exc}") from exc

    if len(jar) == 0:
        raise AuthError(
            f"No active (non-expired) cookies were loaded from {cookies_path}. "
            "Re-export cookies.txt while logged in to contrebombarde.com."
        )
    return jar


def _normalize_url_path(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return parsed.path.rstrip("/").lower()


def _extract_filename_from_content_disposition(header_val: str | None) -> str | None:
    if not header_val:
        return None
    msg = email.message.Message()
    msg["content-disposition"] = header_val
    fname = msg.get_filename()
    if fname:
        return Path(fname).name
    return None


def _guess_audio_content_type(filename: str, header_ct: str | None) -> str:
    if header_ct:
        base_ct = header_ct.split(";", 1)[0].strip().lower()
        if base_ct and base_ct != "application/octet-stream":
            return base_ct
    guessed, _ = mimetypes.guess_type(filename)
    if guessed:
        return guessed
    ext = Path(filename).suffix.lower()
    fallback_map = {
        ".mp3": "audio/mpeg",
        ".flac": "audio/flac",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".oga": "audio/ogg",
        ".opus": "audio/opus",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".mid": "audio/midi",
        ".midi": "audio/midi",
    }
    return fallback_map.get(ext, "application/octet-stream")


class LegacySiteClient:
    """Respectful, authenticated HTTP client for legacy ``contrebombarde.com``."""

    def __init__(
        self,
        cookies_path: Path | str,
        *,
        base_url: str = "https://www.contrebombarde.com",
        delay_sec: float = 2.5,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 60.0,
    ) -> None:
        self.cookies_path = Path(cookies_path)
        self.base_url = base_url.rstrip("/")
        self.delay_sec = max(0.0, float(delay_sec))
        self.user_agent = user_agent
        self.timeout = timeout
        self.cookie_jar = _load_mozilla_cookie_jar(self.cookies_path)
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar)
        )
        self._last_request_at: float | None = None
        self.logged_in_user: dict[str, Any] | None = None

    def _polite_wait(self) -> None:
        if self._last_request_at is None or self.delay_sec <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        remaining = self.delay_sec - elapsed
        if remaining > 0:
            time.sleep(remaining)

    def _open(self, url: str) -> Any:
        self._polite_wait()
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            method="GET",
        )
        try:
            resp = self._opener.open(req, timeout=self.timeout)
        finally:
            self._last_request_at = time.monotonic()
        return resp

    def fetch_html(self, url: str) -> tuple[str, str]:
        """Fetch an HTML page from the legacy site and return ``(html, final_url)``."""
        try:
            with self._open(url) as resp:
                final_url = resp.geturl() or url
                charset = resp.headers.get_content_charset() or "utf-8"
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise AuthError(
                    f"Legacy site returned HTTP {exc.code} for {url}. "
                    "Your session cookies may have expired."
                ) from exc
            raise MigrationError(f"Legacy site HTTP {exc.code} fetching {url}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise MigrationError(f"Network error fetching {url}: {exc.reason}") from exc

        try:
            text = raw.decode(charset, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
        return text, final_url

    def verify_logged_in(self, check_url: str | None = None) -> dict[str, Any]:
        """Verify that cookies authenticate a real legacy user session."""
        target = check_url or f"{self.base_url}/"
        html, final_url = self.fetch_html(target)
        user_info = ContrebombardeParser.parse_logged_in_user(html, final_url)
        if not user_info.get("logged_in"):
            raise AuthError(
                f"Not logged in on legacy site ({final_url}). "
                "Please sign in to contrebombarde.com in your browser and re-export cookies.txt."
            )
        self.logged_in_user = user_info
        return user_info

    def verify_profile_ownership(
        self, profile_url: str, logged_in_user: dict[str, Any] | None = None
    ) -> None:
        """Strictly confirm that ``profile_url`` belongs to the authenticated user."""
        user = logged_in_user or self.logged_in_user
        if not user or not user.get("logged_in"):
            raise AuthError("Cannot verify profile ownership without an active logged-in session.")

        own_profile = user.get("profile_url")
        own_id = (user.get("user_id") or "").strip().lower()
        own_username = (user.get("username") or "").strip().lower()

        req_path = _normalize_url_path(profile_url)
        req_id = (_match_profile_url(profile_url) or "").strip().lower()

        if own_profile and _normalize_url_path(own_profile) == req_path:
            return
        if own_id and req_id and own_id == req_id:
            return
        if own_username and req_id and own_username == req_id:
            return

        raise OwnershipError(
            f"Refusing to migrate profile {profile_url!r}: it does not match the logged-in "
            f"legacy account (username={user.get('username')!r}, user_id={user.get('user_id')!r}, "
            f"profile_url={own_profile!r}). This tool only migrates your own account."
        )

    def verify_recording_ownership(
        self, recording_data: dict[str, Any], logged_in_user: dict[str, Any] | None = None
    ) -> None:
        """Strictly verify that a recording detail page belongs to the logged-in user."""
        user = logged_in_user or self.logged_in_user
        if not user or not user.get("logged_in"):
            raise AuthError("Cannot verify recording ownership without an active logged-in session.")

        rec_uploader = (recording_data.get("uploader_username") or "").strip().lower()
        rec_profile = recording_data.get("uploader_profile_url") or ""
        rec_explicit_uid = (recording_data.get("uploader_user_id") or "").strip().lower()

        # If the legacy page didn't render uploader metadata at all, we cannot contradict
        # ownership of a track already listed under the user's own uploads URL.
        if not rec_uploader and not rec_profile and not rec_explicit_uid:
            return

        own_username = (user.get("username") or "").strip().lower()
        own_id = (user.get("user_id") or "").strip().lower()
        own_profile = user.get("profile_url") or ""

        if own_username and rec_uploader and own_username == rec_uploader:
            return
        if own_profile and rec_profile and _normalize_url_path(own_profile) == _normalize_url_path(
            rec_profile
        ):
            return
        rec_uid = (rec_explicit_uid or _match_profile_url(rec_profile) or "").strip().lower()
        if own_id and rec_uid and own_id == rec_uid:
            return

        raise OwnershipError(
            f"Refusing to migrate recording {recording_data.get('external_source_id')!r} "
            f"({recording_data.get('title')!r}): uploaded by {recording_data.get('uploader_username')!r}, "
            f"not logged-in user {user.get('username')!r}."
        )

    def download_file(
        self,
        url: str,
        dest_path: Path,
        *,
        chunk_size: int = 65536,
    ) -> tuple[Path, int, str]:
        """Stream a binary file (audio or MIDI) from the legacy site to ``dest_path``.

        Returns ``(final_path, size_bytes, content_type)``.
        """
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
        total_bytes = 0
        try:
            with self._open(url) as resp:
                cd_filename = _extract_filename_from_content_disposition(
                    resp.headers.get("Content-Disposition")
                )
                header_ct = resp.headers.get("Content-Type")
                with tmp_path.open("wb") as fh:
                    while True:
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        fh.write(chunk)
                        total_bytes += len(chunk)
        except urllib.error.HTTPError as exc:
            tmp_path.unlink(missing_ok=True)
            raise MigrationError(
                f"Legacy site HTTP {exc.code} downloading {url}: {exc.reason}"
            ) from exc
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            raise MigrationError(f"Failed downloading {url}: {exc}") from exc

        final_path = dest_path
        if cd_filename and dest_path.name.startswith("recording_"):
            safe_name = re.sub(r"[^A-Za-z0-9._\- ]+", "_", cd_filename).strip()
            if safe_name:
                final_path = dest_path.with_name(safe_name)

        os.replace(tmp_path, final_path)
        content_type = _guess_audio_content_type(final_path.name, header_ct)
        return final_path, total_bytes, content_type


class NewSiteImportClient:
    """Bearer-authenticated client for the Contrebombarde Next Import API."""

    def __init__(
        self,
        server_url: str,
        token: str,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 120.0,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.token = token.strip()
        if not self.token:
            raise AuthError("Import token cannot be empty.")
        self.user_agent = user_agent
        self.timeout = timeout

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.server_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            parsed_err: Any = None
            msg = exc.reason
            try:
                parsed_err = json.loads(raw_err)
                if isinstance(parsed_err, dict):
                    msg = str(
                        parsed_err.get("error")
                        or parsed_err.get("detail")
                        or parsed_err.get("message")
                        or raw_err
                    )
            except json.JSONDecodeError:
                if raw_err.strip():
                    msg = raw_err.strip()[:300]
            if exc.code == 401:
                raise AuthError(
                    f"Import API rejected token (HTTP 401): {msg}. "
                    "Generate a fresh Personal Import Token at /import/."
                ) from exc
            raise ImportAPIError(exc.code, msg, parsed_err) from exc
        except urllib.error.URLError as exc:
            raise MigrationError(f"Network error contacting {url}: {exc.reason}") from exc

    def get_status(self) -> dict[str, Any]:
        """``GET /api/v1/import/status/``."""
        return self._request_json("GET", "/api/v1/import/status/")

    def import_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        """``POST /api/v1/import/profile/``."""
        return self._request_json("POST", "/api/v1/import/profile/", payload)

    def import_playlist(self, payload: dict[str, Any]) -> dict[str, Any]:
        """``POST /api/v1/import/playlists/``."""
        return self._request_json("POST", "/api/v1/import/playlists/", payload)

    def init_recording(self, payload: dict[str, Any]) -> dict[str, Any]:
        """``POST /api/v1/import/recordings/init/``."""
        return self._request_json("POST", "/api/v1/import/recordings/init/", payload)

    def upload_file(
        self,
        upload_target: dict[str, Any],
        file_path: Path,
        *,
        content_type: str | None = None,
    ) -> str:
        """Stream a local file directly via ``PUT`` to an ``UploadTarget``.

        Works identically with local-dev signed URLs (relative or absolute) and
        production S3/R2 presigned URLs. Does not attach the API Bearer token so
        presigned S3/R2 requests remain valid.
        """
        raw_url = upload_target.get("url")
        if not raw_url:
            raise MigrationError("Upload target is missing 'url'.")
        url = urllib.parse.urljoin(self.server_url + "/", raw_url)
        method = str(upload_target.get("method") or "PUT").upper()

        size_bytes = file_path.stat().st_size
        headers: dict[str, str] = {
            str(k): str(v) for k, v in (upload_target.get("headers") or {}).items()
        }
        headers["Content-Length"] = str(size_bytes)
        if content_type and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = content_type

        try:
            with file_path.open("rb") as fh:
                body: Any = b"" if size_bytes == 0 else fh
                req = urllib.request.Request(url, data=body, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=max(self.timeout, 300.0)) as resp:
                    resp.read()
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            raise ImportAPIError(
                exc.code,
                f"Direct upload failed to {urllib.parse.urlparse(url).netloc or self.server_url}: "
                f"{err_body or exc.reason}",
            ) from exc
        except urllib.error.URLError as exc:
            raise MigrationError(f"Direct upload network error: {exc.reason}") from exc

        return str(upload_target.get("object_key") or "")

    def complete_recording(
        self,
        recording_id: str,
        audio_object_key: str,
        midi_object_key: str | None = None,
    ) -> dict[str, Any]:
        """``POST /api/v1/import/recordings/{recording_id}/complete/``."""
        payload: dict[str, Any] = {
            "audio_object_key": audio_object_key,
            "midi_object_key": midi_object_key or "",
        }
        return self._request_json(
            "POST", f"/api/v1/import/recordings/{recording_id}/complete/", payload
        )


class MigrationState:
    """Resumable JSON checkpoint state for multi-track migrations."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.imported_ids: set[str] = set()
        self.failed_ids: dict[str, str] = {}
        self.profile_migrated: bool = False
        self.updated_at: str | None = None
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        self.imported_ids = {str(x) for x in (data.get("imported_ids") or [])}
        raw_failed = data.get("failed_ids") or {}
        if isinstance(raw_failed, dict):
            self.failed_ids = {str(k): str(v) for k, v in raw_failed.items()}
        elif isinstance(raw_failed, list):
            self.failed_ids = {str(k): "previous failure" for k in raw_failed}
        self.profile_migrated = bool(data.get("profile_migrated", False))
        self.updated_at = data.get("updated_at")

    def save(self) -> None:
        self.updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "profile_migrated": self.profile_migrated,
            "imported_ids": sorted(self.imported_ids),
            "failed_ids": dict(sorted(self.failed_ids.items())),
            "updated_at": self.updated_at,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=f".{self.path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def is_imported(self, external_id: str) -> bool:
        return str(external_id) in self.imported_ids

    def mark_imported(self, external_id: str) -> None:
        ext = str(external_id)
        self.imported_ids.add(ext)
        self.failed_ids.pop(ext, None)
        self.save()

    def mark_failed(self, external_id: str, reason: str) -> None:
        self.failed_ids[str(external_id)] = reason
        self.save()

    def mark_profile_migrated(self) -> None:
        self.profile_migrated = True
        self.save()
