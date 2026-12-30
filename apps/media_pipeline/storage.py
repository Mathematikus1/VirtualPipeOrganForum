"""External hot storage and verified cold-archive backends.

Hot storage backends (audio streams, raw uploads, MIDI, waveforms):
  - LocalStorage (STORAGE_BACKEND=local): filesystem under LOCAL_MEDIA_ROOT
  - S3Storage (STORAGE_BACKEND=s3): any S3-compatible provider (R2, Hetzner, AWS, B2, GCS, MinIO)

Cold archive backends (verified lossless FLAC masters & long-term archives):
  - LocalColdArchive (COLD_ARCHIVE_BACKEND=local): filesystem under LOCAL_COLD_ARCHIVE_ROOT
  - SFTPColdArchive (COLD_ARCHIVE_BACKEND=sftp): SFTP / Hetzner Storage Box (port 23)
  - S3ColdArchive (COLD_ARCHIVE_BACKEND=s3): secondary S3/Glacier/B2 cold bucket
"""
from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import logging
import mimetypes
import os
import posixpath
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable
from urllib.parse import quote

from django.conf import settings
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner

logger = logging.getLogger(__name__)

CHUNK_SIZE = 64 * 1024  # 64 KiB streaming buffer (keeps memory ~constant)
LOCAL_UPLOAD_SIGNER_SALT = "apps.media_pipeline.local_upload"
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"

_SAFE_FILENAME_RE = re.compile(r'[^A-Za-z0-9._ -]+')


class StorageError(Exception):
    """Base error for media storage and archive operations."""


class InvalidKeyError(StorageError):
    """Raised when an object key is empty or attempts path traversal."""


class ObjectNotFoundError(StorageError):
    """Raised when a requested object does not exist in storage."""


class UploadTooLargeError(StorageError):
    """Raised when a streamed upload exceeds the configured max_bytes limit."""


@dataclass(frozen=True)
class ObjectMeta:
    """Metadata describing an object stored in a hot storage backend."""

    key: str
    size_bytes: int
    content_type: str = ""
    etag: str = ""


@dataclass(frozen=True)
class UploadTarget:
    """Instructions for a client to upload a file to hot storage."""

    method: str
    url: str
    headers: dict[str, str]
    object_key: str
    direct: bool


def sanitize_object_key(key: str) -> str:
    """Validate and normalize a relative storage object key.

    Rejects empty keys, control characters, backslashes, dot-prefixed segments
    (e.g. ``.part``, ``.env``), and any ``..`` path segments.
    """
    if not key or "\\" in key or any(ord(c) < 32 or ord(c) == 127 for c in key):
        raise InvalidKeyError(f"Invalid object key: {key!r}")

    normalized = key.lstrip("/")
    if not normalized:
        raise InvalidKeyError("Object key cannot be empty")

    parts = [p for p in normalized.split("/") if p != ""]
    if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
        raise InvalidKeyError(f"Unsafe object key: {key!r}")

    return "/".join(parts)


def safe_local_path(root: Path, key: str) -> Path:
    """Resolve an object key strictly within ``root``, preventing traversal and symlinks."""
    clean_key = sanitize_object_key(key)
    root_resolved = root.resolve()

    # Reject symlinks on any path component beneath root before resolving
    current = root_resolved
    for part in Path(clean_key).parts:
        current = current / part
        if current.is_symlink():
            raise InvalidKeyError(f"Symlink blocked for key: {key!r}")

    candidate = (root_resolved / clean_key).resolve()
    if candidate == root_resolved or not candidate.is_relative_to(root_resolved):
        raise InvalidKeyError(f"Path traversal blocked for key: {key!r}")
    if candidate.is_symlink():
        raise InvalidKeyError(f"Symlink blocked for key: {key!r}")
    return candidate


def _sanitize_download_filename(filename: str) -> str:
    """Return an ASCII-safe filename for Content-Disposition headers."""
    base = Path(filename).name
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip(" .")
    return cleaned or "download"


def _sha256_file(path: Path) -> str:
    """Compute hex SHA-256 of a local file in 64 KiB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def sign_local_upload_token(
    key: str,
    content_type: str,
    max_bytes: int,
    ttl: int = 900,
) -> str:
    """Create a tamper-proof signed upload token for LocalStorage PUT uploads."""
    clean_key = sanitize_object_key(key)
    signer = TimestampSigner(salt=LOCAL_UPLOAD_SIGNER_SALT)
    payload = {
        "key": clean_key,
        "content_type": content_type,
        "max_bytes": int(max_bytes),
        "exp": int(time.time()) + int(ttl),
    }
    return signer.sign_object(payload)


def verify_local_upload_token(token: str) -> dict:
    """Validate and decode a LocalStorage upload token.

    Raises BadSignature or SignatureExpired if invalid or expired.
    """
    signer = TimestampSigner(salt=LOCAL_UPLOAD_SIGNER_SALT)
    payload = signer.unsign_object(token, max_age=3600)
    if not isinstance(payload, dict) or "key" not in payload or "max_bytes" not in payload:
        raise BadSignature("Malformed upload token payload")
    try:
        exp = int(payload.get("exp", 0))
    except (TypeError, ValueError) as exc:
        raise BadSignature("Malformed upload token expiry") from exc
    if exp <= 0 or time.time() > exp:
        raise SignatureExpired("Upload token has expired")
    payload["key"] = sanitize_object_key(str(payload["key"]))
    payload["max_bytes"] = int(payload["max_bytes"])
    payload["content_type"] = str(payload.get("content_type", ""))
    return payload


@runtime_checkable
class HotStorageBackend(Protocol):
    """Protocol for hot object storage backends (Local filesystem or S3-compatible)."""

    backend_name: str
    supports_direct_upload: bool

    def create_upload_target(
        self,
        key: str,
        content_type: str,
        max_bytes: int,
        ttl: int = 900,
    ) -> UploadTarget: ...

    def put_file(
        self,
        key: str,
        src_path: Path,
        content_type: str,
        cache_control: str | None = None,
    ) -> ObjectMeta: ...

    def put_stream(
        self,
        key: str,
        stream: BinaryIO,
        content_type: str,
        max_bytes: int | None = None,
    ) -> ObjectMeta: ...

    def get_to_file(self, key: str, dest_path: Path) -> Path: ...

    def head(self, key: str) -> ObjectMeta | None: ...

    def delete(self, key: str) -> None: ...

    def get_playback_url(
        self,
        key: str,
        ttl: int = 3600,
        download_filename: str | None = None,
    ) -> str: ...


class LocalStorage:
    """Filesystem-backed hot storage under ``settings.LOCAL_MEDIA_ROOT``."""

    backend_name = "local"
    supports_direct_upload = False

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else Path(settings.LOCAL_MEDIA_ROOT)
        self.root.mkdir(parents=True, exist_ok=True)

    def resolve_path(self, key: str) -> Path:
        """Return the safe resolved filesystem path for ``key``."""
        return safe_local_path(self.root, key)

    def create_upload_target(
        self,
        key: str,
        content_type: str,
        max_bytes: int,
        ttl: int = 900,
    ) -> UploadTarget:
        clean_key = sanitize_object_key(key)
        token = sign_local_upload_token(
            key=clean_key,
            content_type=content_type,
            max_bytes=max_bytes,
            ttl=ttl,
        )
        headers: dict[str, str] = {}
        if content_type:
            headers["Content-Type"] = content_type
        return UploadTarget(
            method="PUT",
            url=f"/media-pipeline/local-upload/{token}/",
            headers=headers,
            object_key=clean_key,
            direct=False,
        )

    def put_file(
        self,
        key: str,
        src_path: Path,
        content_type: str,
        cache_control: str | None = None,
    ) -> ObjectMeta:
        del cache_control  # Applied by HTTP view for local streaming
        clean_key = sanitize_object_key(key)
        src = Path(src_path)
        if src.is_symlink():
            raise StorageError(f"Refusing to read symlink file: {src}")
        with src.open("rb") as fh:
            return self.put_stream(clean_key, fh, content_type=content_type)

    def put_stream(
        self,
        key: str,
        stream: BinaryIO,
        content_type: str,
        max_bytes: int | None = None,
    ) -> ObjectMeta:
        clean_key = sanitize_object_key(key)
        target = self.resolve_path(clean_key)
        if target.is_symlink():
            raise InvalidKeyError(f"Refusing to write to symlink target: {clean_key!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.parent / f".{target.name}.{uuid.uuid4().hex}.part"

        total_bytes = 0
        md5 = hashlib.md5(usedforsecurity=False)
        try:
            with tmp_path.open("wb") as out:
                while True:
                    chunk = stream.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if max_bytes is not None and total_bytes > max_bytes:
                        raise UploadTooLargeError(
                            f"Upload exceeded max_bytes limit ({max_bytes} bytes)"
                        )
                    out.write(chunk)
                    md5.update(chunk)
            if target.is_symlink():
                raise InvalidKeyError(f"Refusing to overwrite symlink target: {clean_key!r}")
            os.replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

        return ObjectMeta(
            key=clean_key,
            size_bytes=total_bytes,
            content_type=content_type,
            etag=md5.hexdigest(),
        )

    def get_to_file(self, key: str, dest_path: Path) -> Path:
        src = self.resolve_path(key)
        if src.is_symlink():
            raise InvalidKeyError(f"Refusing to read symlink object: {key!r}")
        if not src.is_file():
            raise ObjectNotFoundError(f"Local media object not found: {key}")
        dest = Path(dest_path)
        if dest.is_symlink():
            raise StorageError(f"Refusing to write to symlink destination: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with src.open("rb") as in_fh, dest.open("wb") as out_fh:
            shutil.copyfileobj(in_fh, out_fh, length=CHUNK_SIZE)
        return dest

    def head(self, key: str) -> ObjectMeta | None:
        clean_key = sanitize_object_key(key)
        path = self.resolve_path(clean_key)
        if path.is_symlink() or not path.is_file():
            return None
        guessed_type, _ = mimetypes.guess_type(path.name)
        return ObjectMeta(
            key=clean_key,
            size_bytes=path.stat().st_size,
            content_type=guessed_type or "application/octet-stream",
            etag="",
        )

    def delete(self, key: str) -> None:
        try:
            path = self.resolve_path(key)
        except InvalidKeyError:
            return
        if path.is_symlink():
            return
        path.unlink(missing_ok=True)

    def get_playback_url(
        self,
        key: str,
        ttl: int = 3600,
        download_filename: str | None = None,
    ) -> str:
        del ttl
        clean_key = sanitize_object_key(key)
        quoted_key = quote(clean_key, safe="/")
        url = f"/media-pipeline/stream/{quoted_key}"
        if download_filename:
            safe_name = _sanitize_download_filename(download_filename)
            url = f"{url}?download={quote(safe_name)}"
        return url


class _BoundedStreamReader:
    """File-like wrapper that enforces max_bytes while streaming to S3."""

    def __init__(self, stream: BinaryIO, max_bytes: int | None = None) -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self.bytes_read = 0
        self._md5 = hashlib.md5(usedforsecurity=False)

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size if size and size > 0 else CHUNK_SIZE)
        if not chunk:
            return b""
        self.bytes_read += len(chunk)
        if self._max_bytes is not None and self.bytes_read > self._max_bytes:
            raise UploadTooLargeError(
                f"Upload exceeded max_bytes limit ({self._max_bytes} bytes)"
            )
        self._md5.update(chunk)
        return chunk

    @property
    def md5_hex(self) -> str:
        return self._md5.hexdigest()


class S3Storage:
    """S3-compatible hot object storage (R2, Hetzner, AWS S3, Backblaze B2, GCS, MinIO)."""

    backend_name = "s3"
    supports_direct_upload = True

    def __init__(
        self,
        bucket_name: str | None = None,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        public_base_url: str | None = None,
        addressing_style: str | None = None,
    ) -> None:
        self.bucket_name = bucket_name if bucket_name is not None else settings.S3_BUCKET_NAME
        self.endpoint_url = (
            endpoint_url if endpoint_url is not None else settings.S3_ENDPOINT_URL
        ) or None
        self.region_name = (
            region_name if region_name is not None else settings.S3_REGION_NAME
        ) or "auto"
        self.access_key_id = (
            access_key_id if access_key_id is not None else settings.S3_ACCESS_KEY_ID
        )
        self.secret_access_key = (
            secret_access_key if secret_access_key is not None else settings.S3_SECRET_ACCESS_KEY
        )
        self.public_base_url = (
            (public_base_url if public_base_url is not None else settings.S3_PUBLIC_BASE_URL)
            or ""
        ).rstrip("/")
        self.addressing_style = (
            addressing_style if addressing_style is not None else settings.S3_ADDRESSING_STYLE
        ) or "virtual"
        self._client = None

    def _get_client(self):
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint_url,
                region_name=self.region_name,
                aws_access_key_id=self.access_key_id or None,
                aws_secret_access_key=self.secret_access_key or None,
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": self.addressing_style},
                ),
            )
        return self._client

    def create_upload_target(
        self,
        key: str,
        content_type: str,
        max_bytes: int,
        ttl: int = 900,
    ) -> UploadTarget:
        from botocore.exceptions import BotoCoreError, ClientError

        del max_bytes  # Verified server-side via head() after upload completes
        clean_key = sanitize_object_key(key)
        params: dict[str, str] = {
            "Bucket": self.bucket_name,
            "Key": clean_key,
        }
        headers: dict[str, str] = {}
        if content_type:
            params["ContentType"] = content_type
            headers["Content-Type"] = content_type

        try:
            url = self._get_client().generate_presigned_url(
                ClientMethod="put_object",
                Params=params,
                ExpiresIn=int(ttl),
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"S3 presigned upload URL failed for {clean_key}: {exc}") from exc
        return UploadTarget(
            method="PUT",
            url=url,
            headers=headers,
            object_key=clean_key,
            direct=True,
        )

    def put_file(
        self,
        key: str,
        src_path: Path,
        content_type: str,
        cache_control: str | None = None,
    ) -> ObjectMeta:
        from botocore.exceptions import BotoCoreError, ClientError

        clean_key = sanitize_object_key(key)
        src = Path(src_path)
        if src.is_symlink():
            raise StorageError(f"Refusing to read symlink file: {src}")
        effective_cache = (
            IMMUTABLE_CACHE_CONTROL if cache_control is None else cache_control
        )
        extra_args: dict[str, str] = {}
        if content_type:
            extra_args["ContentType"] = content_type
        if effective_cache:
            extra_args["CacheControl"] = effective_cache

        try:
            self._get_client().upload_file(
                str(src),
                self.bucket_name,
                clean_key,
                ExtraArgs=extra_args or None,
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"S3 upload_file failed for {clean_key}: {exc}") from exc
        meta = self.head(clean_key)
        if meta is not None:
            return meta
        return ObjectMeta(
            key=clean_key,
            size_bytes=src.stat().st_size,
            content_type=content_type,
        )

    def put_stream(
        self,
        key: str,
        stream: BinaryIO,
        content_type: str,
        max_bytes: int | None = None,
    ) -> ObjectMeta:
        from botocore.exceptions import BotoCoreError, ClientError

        clean_key = sanitize_object_key(key)
        bounded = _BoundedStreamReader(stream, max_bytes=max_bytes)
        extra_args: dict[str, str] = {}
        if content_type:
            extra_args["ContentType"] = content_type

        try:
            self._get_client().upload_fileobj(
                bounded,
                self.bucket_name,
                clean_key,
                ExtraArgs=extra_args or None,
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"S3 upload_fileobj failed for {clean_key}: {exc}") from exc
        return ObjectMeta(
            key=clean_key,
            size_bytes=bounded.bytes_read,
            content_type=content_type,
            etag=bounded.md5_hex,
        )

    def get_to_file(self, key: str, dest_path: Path) -> Path:
        from botocore.exceptions import BotoCoreError, ClientError

        clean_key = sanitize_object_key(key)
        dest = Path(dest_path)
        if dest.is_symlink():
            raise StorageError(f"Refusing to write to symlink destination: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._get_client().download_file(self.bucket_name, clean_key, str(dest))
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                raise ObjectNotFoundError(f"S3 object not found: {clean_key}") from exc
            raise StorageError(f"S3 download failed for {clean_key}: {exc}") from exc
        except BotoCoreError as exc:
            raise StorageError(f"S3 download failed for {clean_key}: {exc}") from exc
        return dest

    def head(self, key: str) -> ObjectMeta | None:
        from botocore.exceptions import BotoCoreError, ClientError

        clean_key = sanitize_object_key(key)
        try:
            resp = self._get_client().head_object(Bucket=self.bucket_name, Key=clean_key)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                return None
            raise StorageError(f"S3 head_object failed for {clean_key}: {exc}") from exc
        except BotoCoreError as exc:
            raise StorageError(f"S3 head_object failed for {clean_key}: {exc}") from exc

        return ObjectMeta(
            key=clean_key,
            size_bytes=int(resp.get("ContentLength", 0)),
            content_type=str(resp.get("ContentType", "")),
            etag=str(resp.get("ETag", "")).strip('"'),
        )

    def delete(self, key: str) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        clean_key = sanitize_object_key(key)
        try:
            self._get_client().delete_object(Bucket=self.bucket_name, Key=clean_key)
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"S3 delete_object failed for {clean_key}: {exc}") from exc

    def get_playback_url(
        self,
        key: str,
        ttl: int = 3600,
        download_filename: str | None = None,
    ) -> str:
        from botocore.exceptions import BotoCoreError, ClientError

        clean_key = sanitize_object_key(key)
        if self.public_base_url and not download_filename:
            return f"{self.public_base_url}/{quote(clean_key, safe='/')}"

        params: dict[str, str] = {
            "Bucket": self.bucket_name,
            "Key": clean_key,
        }
        if download_filename:
            safe_name = _sanitize_download_filename(download_filename)
            params["ResponseContentDisposition"] = f'attachment; filename="{safe_name}"'

        try:
            return self._get_client().generate_presigned_url(
                ClientMethod="get_object",
                Params=params,
                ExpiresIn=int(ttl),
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"S3 presigned playback URL failed for {clean_key}: {exc}") from exc


@runtime_checkable
class ColdArchiveBackend(Protocol):
    """Protocol for verified cold archive storage (Local, SFTP, secondary S3)."""

    backend_name: str

    def put_and_verify(
        self,
        key: str,
        src_path: Path,
        expected_sha256: str,
    ) -> tuple[bool, str]: ...

    def exists_and_matches(
        self,
        key: str,
        expected_size: int,
        expected_sha256: str | None = None,
    ) -> bool: ...

    def get_to_file(self, key: str, dest_path: Path) -> Path: ...

    def delete(self, key: str) -> None: ...


class LocalColdArchive:
    """Local filesystem cold archive with full read-back SHA-256 verification."""

    backend_name = "local"

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else Path(settings.LOCAL_COLD_ARCHIVE_ROOT)
        self.root.mkdir(parents=True, exist_ok=True)

    def resolve_path(self, key: str) -> Path:
        return safe_local_path(self.root, key)

    @staticmethod
    def _sidecar_path(target: Path) -> Path:
        return target.with_name(f"{target.name}.sha256")

    def put_and_verify(
        self,
        key: str,
        src_path: Path,
        expected_sha256: str,
    ) -> tuple[bool, str]:
        try:
            src = Path(src_path)
            if src.is_symlink():
                return False, f"Refusing to archive symlink source: {src}"
            if not src.is_file():
                return False, f"Source file does not exist: {src}"
            expected_size = src.stat().st_size
            expected_hex = expected_sha256.strip().lower()

            target = self.resolve_path(key)
            if target.is_symlink():
                return False, f"Refusing to write to symlink archive target: {key}"
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.parent / f".{target.name}.{uuid.uuid4().hex}.part"

            try:
                with src.open("rb") as in_fh, tmp_path.open("wb") as out_fh:
                    shutil.copyfileobj(in_fh, out_fh, length=CHUNK_SIZE)
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
                if target.is_symlink():
                    raise InvalidKeyError(f"Refusing to overwrite symlink archive target: {key!r}")
                os.replace(tmp_path, target)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise

            # Re-read stored archive file from disk to verify full size & SHA-256
            stored_size = target.stat().st_size
            if stored_size != expected_size:
                target.unlink(missing_ok=True)
                return (
                    False,
                    f"Size mismatch after write: expected {expected_size}, got {stored_size}",
                )

            actual_hex = _sha256_file(target)
            if actual_hex != expected_hex:
                target.unlink(missing_ok=True)
                return (
                    False,
                    f"SHA-256 mismatch after write: expected {expected_hex}, got {actual_hex}",
                )

            sidecar = self._sidecar_path(target)
            sidecar.write_text(f"{expected_hex}  {target.name}\n", encoding="utf-8")
            return True, "verified"
        except Exception as exc:  # noqa: BLE001
            logger.exception("LocalColdArchive put_and_verify failed for %s", key)
            return False, str(exc)

    def exists_and_matches(
        self,
        key: str,
        expected_size: int,
        expected_sha256: str | None = None,
    ) -> bool:
        try:
            target = self.resolve_path(key)
        except InvalidKeyError:
            return False
        if target.is_symlink() or not target.is_file():
            return False
        if target.stat().st_size != expected_size:
            return False
        if expected_sha256:
            return _sha256_file(target) == expected_sha256.strip().lower()
        return True

    def get_to_file(self, key: str, dest_path: Path) -> Path:
        target = self.resolve_path(key)
        if target.is_symlink():
            raise InvalidKeyError(f"Refusing to read symlink archive object: {key!r}")
        if not target.is_file():
            raise ObjectNotFoundError(f"Cold archive object not found: {key}")
        dest = Path(dest_path)
        if dest.is_symlink():
            raise StorageError(f"Refusing to write to symlink destination: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with target.open("rb") as in_fh, dest.open("wb") as out_fh:
            shutil.copyfileobj(in_fh, out_fh, length=CHUNK_SIZE)
        return dest

    def delete(self, key: str) -> None:
        try:
            target = self.resolve_path(key)
        except InvalidKeyError:
            return
        if target.is_symlink():
            return
        target.unlink(missing_ok=True)
        self._sidecar_path(target).unlink(missing_ok=True)


class SFTPColdArchive:
    """SFTP cold archive backend (designed for Hetzner Storage Box BX11/BX21)."""

    backend_name = "sftp"

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        private_key_path: str | None = None,
        remote_root: str | None = None,
        verify_checksum: bool = True,
        timeout: int = 30,
        known_hosts_path: str | None = None,
        host_key_fingerprint: str | None = None,
        insecure_auto_add: bool | None = None,
    ) -> None:
        self.host = host if host is not None else settings.COLD_SFTP_HOST
        self.port = int(port if port is not None else settings.COLD_SFTP_PORT)
        self.username = username if username is not None else settings.COLD_SFTP_USERNAME
        self.password = password if password is not None else settings.COLD_SFTP_PASSWORD
        self.private_key_path = (
            private_key_path
            if private_key_path is not None
            else settings.COLD_SFTP_PRIVATE_KEY_PATH
        )
        self.remote_root = (
            (remote_root if remote_root is not None else settings.COLD_SFTP_REMOTE_ROOT)
            or "/virtual-pipe-organ-archive"
        ).rstrip("/")
        self.verify_checksum = verify_checksum
        self.timeout = timeout
        self.known_hosts_path = (
            known_hosts_path
            if known_hosts_path is not None
            else str(getattr(settings, "COLD_SFTP_KNOWN_HOSTS_PATH", "") or "")
        ).strip()
        self.host_key_fingerprint = (
            host_key_fingerprint
            if host_key_fingerprint is not None
            else str(getattr(settings, "COLD_SFTP_HOST_KEY_FINGERPRINT", "") or "")
        ).strip()
        self.insecure_auto_add = (
            bool(insecure_auto_add)
            if insecure_auto_add is not None
            else bool(getattr(settings, "COLD_SFTP_INSECURE_AUTO_ADD_HOST_KEYS", False))
        )

    def _remote_path(self, key: str) -> str:
        clean_key = sanitize_object_key(key)
        norm_root = posixpath.normpath(self.remote_root or "/")
        candidate = posixpath.normpath(posixpath.join(norm_root, clean_key))
        if norm_root == "/":
            if not candidate.startswith("/") or candidate == "/":
                raise InvalidKeyError(f"SFTP path traversal blocked for key: {key!r}")
        else:
            if candidate == norm_root or not candidate.startswith(f"{norm_root}/"):
                raise InvalidKeyError(f"SFTP path traversal blocked for key: {key!r}")
        return candidate

    def _connect(self):
        import paramiko

        if not self.host or not self.username:
            raise StorageError("SFTP cold archive host/username not configured")

        if not self.private_key_path and not self.password:
            raise StorageError(
                "SFTP cold archive requires COLD_SFTP_PRIVATE_KEY_PATH or COLD_SFTP_PASSWORD."
            )

        client = paramiko.SSHClient()

        if self.known_hosts_path:
            kh_path = Path(self.known_hosts_path)
            if not kh_path.is_file():
                raise StorageError(f"SFTP known_hosts file does not exist: {self.known_hosts_path}")
            client.load_host_keys(str(kh_path))
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
        elif self.host_key_fingerprint:
            expected_fp = self.host_key_fingerprint

            class _PinnedFingerprintPolicy(paramiko.MissingHostKeyPolicy):
                def missing_host_key(self, _client, hostname, key) -> None:
                    actual_fp = (
                        f"SHA256:{base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode('ascii').rstrip('=')}"
                    )
                    if not hmac.compare_digest(actual_fp, expected_fp):
                        raise paramiko.SSHException(
                            f"SFTP host key fingerprint mismatch for {hostname}: "
                            f"expected {expected_fp}, got {actual_fp}"
                        )

            client.set_missing_host_key_policy(_PinnedFingerprintPolicy())
        elif getattr(settings, "DEBUG", False) and self.insecure_auto_add:
            logger.warning(
                "SECURITY WARNING: COLD_SFTP_INSECURE_AUTO_ADD_HOST_KEYS is enabled in DEBUG mode; "
                "accepting unverified SFTP host key for %s:%s",
                self.host,
                self.port,
            )
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        else:
            raise StorageError(
                "SFTP host key verification is required. "
                "Configure COLD_SFTP_KNOWN_HOSTS_PATH or COLD_SFTP_HOST_KEY_FINGERPRINT."
            )

        connect_kwargs: dict = {
            "hostname": self.host,
            "port": self.port,
            "username": self.username,
            "timeout": self.timeout,
            "banner_timeout": self.timeout,
            "auth_timeout": self.timeout,
            "allow_agent": False,
            "look_for_keys": False,
        }
        if self.private_key_path:
            connect_kwargs["key_filename"] = self.private_key_path
            if self.password:
                connect_kwargs["passphrase"] = self.password
        else:
            connect_kwargs["password"] = self.password

        client.connect(**connect_kwargs)
        sftp = client.open_sftp()
        return client, sftp

    @staticmethod
    def _mkdir_p(sftp, remote_dir: str) -> None:
        parts = remote_dir.strip("/").split("/")
        current = "/" if remote_dir.startswith("/") else ""
        for part in parts:
            if not part:
                continue
            current = posixpath.join(current, part)
            try:
                sftp.stat(current)
            except FileNotFoundError:
                try:
                    sftp.mkdir(current)
                except OSError:
                    # Handle race where directory was created concurrently
                    sftp.stat(current)

    @staticmethod
    def _atomic_rename(sftp, src_remote: str, dst_remote: str) -> None:
        if hasattr(sftp, "posix_rename"):
            try:
                sftp.posix_rename(src_remote, dst_remote)
                return
            except OSError:
                pass
        try:
            sftp.remove(dst_remote)
        except FileNotFoundError:
            pass
        sftp.rename(src_remote, dst_remote)

    @staticmethod
    def _sha256_remote(sftp, remote_path: str) -> str:
        digest = hashlib.sha256()
        with sftp.open(remote_path, "rb") as remote_fh:
            remote_fh.prefetch()
            while True:
                chunk = remote_fh.read(CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _safe_remove_remote(sftp, path: str) -> None:
        try:
            sftp.remove(path)
        except Exception:  # noqa: BLE001
            pass

    def put_and_verify(
        self,
        key: str,
        src_path: Path,
        expected_sha256: str,
    ) -> tuple[bool, str]:
        client = None
        sftp = None
        remote_path = ""
        remote_part = ""
        renamed = False
        verified_ok = False
        try:
            src = Path(src_path)
            if src.is_symlink():
                return False, f"Refusing to archive symlink source: {src}"
            if not src.is_file():
                return False, f"Source file not found: {src}"
            local_size = src.stat().st_size
            expected_hex = expected_sha256.strip().lower()

            remote_path = self._remote_path(key)
            remote_part = f"{remote_path}.{uuid.uuid4().hex[:8]}.part"
            remote_sidecar = f"{remote_path}.sha256"
            remote_dir = posixpath.dirname(remote_path)

            client, sftp = self._connect()
            self._mkdir_p(sftp, remote_dir)

            # Upload to unique temporary .part path, then rename atomically
            sftp.put(str(src), remote_part, confirm=True)
            self._atomic_rename(sftp, remote_part, remote_path)
            renamed = True

            # Verify remote file size matches exactly
            remote_stat = sftp.stat(remote_path)
            if remote_stat.st_size != local_size:
                self._safe_remove_remote(sftp, remote_path)
                self._safe_remove_remote(sftp, remote_part)
                return (
                    False,
                    f"SFTP size mismatch: expected {local_size}, got {remote_stat.st_size}",
                )

            # Optionally re-read remote file to verify SHA-256 end-to-end
            if self.verify_checksum:
                remote_hex = self._sha256_remote(sftp, remote_path)
                if remote_hex != expected_hex:
                    self._safe_remove_remote(sftp, remote_path)
                    self._safe_remove_remote(sftp, remote_part)
                    return (
                        False,
                        f"SFTP SHA-256 mismatch: expected {expected_hex}, got {remote_hex}",
                    )

            # Write sidecar checksum file after verification succeeds
            basename = posixpath.basename(remote_path)
            with sftp.open(remote_sidecar, "wb") as sidecar_fh:
                sidecar_fh.write(f"{expected_hex}  {basename}\n".encode("utf-8"))

            verified_ok = True
            return True, "verified"
        except Exception as exc:  # noqa: BLE001
            if sftp is not None and not verified_ok:
                if remote_part:
                    self._safe_remove_remote(sftp, remote_part)
                if renamed and remote_path:
                    self._safe_remove_remote(sftp, remote_path)
            logger.warning("SFTPColdArchive put_and_verify failed for %s: %s", key, exc)
            return False, str(exc)
        finally:
            if sftp is not None:
                try:
                    sftp.close()
                except Exception:  # noqa: BLE001
                    pass
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass

    def exists_and_matches(
        self,
        key: str,
        expected_size: int,
        expected_sha256: str | None = None,
    ) -> bool:
        client = None
        sftp = None
        try:
            remote_path = self._remote_path(key)
            client, sftp = self._connect()
            remote_stat = sftp.stat(remote_path)
            if remote_stat.st_size != expected_size:
                return False
            if expected_sha256:
                expected_hex = expected_sha256.strip().lower()
                if self.verify_checksum:
                    return self._sha256_remote(sftp, remote_path) == expected_hex
                sidecar_path = f"{remote_path}.sha256"
                with sftp.open(sidecar_path, "rb") as fh:
                    stored = fh.read(256).decode("utf-8", errors="ignore").split()
                    return bool(stored) and stored[0].lower() == expected_hex
            return True
        except Exception:  # noqa: BLE001
            return False
        finally:
            if sftp is not None:
                try:
                    sftp.close()
                except Exception:  # noqa: BLE001
                    pass
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass

    def get_to_file(self, key: str, dest_path: Path) -> Path:
        client = None
        sftp = None
        try:
            remote_path = self._remote_path(key)
            dest = Path(dest_path)
            if dest.is_symlink():
                raise StorageError(f"Refusing to write to symlink destination: {dest}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            client, sftp = self._connect()
            sftp.get(remote_path, str(dest))
            return dest
        except FileNotFoundError as exc:
            raise ObjectNotFoundError(f"SFTP archive object not found: {key}") from exc
        except StorageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise StorageError(f"SFTP get_to_file failed for {key}: {exc}") from exc
        finally:
            if sftp is not None:
                try:
                    sftp.close()
                except Exception:  # noqa: BLE001
                    pass
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass

    def delete(self, key: str) -> None:
        client = None
        sftp = None
        try:
            remote_path = self._remote_path(key)
            client, sftp = self._connect()
            for candidate in (remote_path, f"{remote_path}.sha256", f"{remote_path}.part"):
                try:
                    sftp.remove(candidate)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if getattr(exc, "errno", None) == errno.ENOENT:
                        continue
                    raise
        except StorageError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("SFTPColdArchive delete failed for %s: %s", key, exc)
            raise StorageError(f"SFTP delete failed for {key}: {exc}") from exc
        finally:
            if sftp is not None:
                try:
                    sftp.close()
                except Exception:  # noqa: BLE001
                    pass
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass


class S3ColdArchive:
    """Secondary S3/Glacier/Backblaze B2 bucket cold archive with verification."""

    backend_name = "s3"

    def __init__(
        self,
        bucket_name: str | None = None,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
    ) -> None:
        self.bucket_name = (
            bucket_name if bucket_name is not None else settings.COLD_S3_BUCKET_NAME
        )
        self.endpoint_url = (
            endpoint_url if endpoint_url is not None else settings.COLD_S3_ENDPOINT_URL
        ) or None
        self.region_name = (
            region_name if region_name is not None else settings.COLD_S3_REGION_NAME
        ) or "auto"
        self.access_key_id = (
            access_key_id if access_key_id is not None else settings.COLD_S3_ACCESS_KEY_ID
        )
        self.secret_access_key = (
            secret_access_key
            if secret_access_key is not None
            else settings.COLD_S3_SECRET_ACCESS_KEY
        )
        self._client = None

    def _get_client(self):
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint_url,
                region_name=self.region_name,
                aws_access_key_id=self.access_key_id or None,
                aws_secret_access_key=self.secret_access_key or None,
                config=Config(signature_version="s3v4"),
            )
        return self._client

    def put_and_verify(
        self,
        key: str,
        src_path: Path,
        expected_sha256: str,
    ) -> tuple[bool, str]:
        try:
            if not self.bucket_name:
                return False, "COLD_S3_BUCKET_NAME is not configured"
            clean_key = sanitize_object_key(key)
            src = Path(src_path)
            if src.is_symlink():
                return False, f"Refusing to archive symlink source: {src}"
            if not src.is_file():
                return False, f"Source file not found: {src}"
            local_size = src.stat().st_size
            expected_hex = expected_sha256.strip().lower()

            # Compute MD5 for single-part ETag verification when applicable
            md5 = hashlib.md5(usedforsecurity=False)
            with src.open("rb") as fh:
                while True:
                    chunk = fh.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    md5.update(chunk)
            local_md5 = md5.hexdigest()

            guessed_type, _ = mimetypes.guess_type(src.name)
            extra_args = {
                "ContentType": guessed_type or "application/octet-stream",
                "Metadata": {"sha256": expected_hex},
            }
            client = self._get_client()
            client.upload_file(str(src), self.bucket_name, clean_key, ExtraArgs=extra_args)

            head_resp = client.head_object(Bucket=self.bucket_name, Key=clean_key)
            remote_size = int(head_resp.get("ContentLength", -1))
            if remote_size != local_size:
                return (
                    False,
                    f"Cold S3 size mismatch: expected {local_size}, got {remote_size}",
                )

            remote_meta = {
                k.lower(): v for k, v in (head_resp.get("Metadata") or {}).items()
            }
            if remote_meta.get("sha256", "").lower() != expected_hex:
                return False, "Cold S3 metadata sha256 verification failed"

            etag = str(head_resp.get("ETag", "")).strip('"')
            # Non-multipart S3 ETags equal the raw MD5 hex digest
            if etag and "-" not in etag and etag.lower() != local_md5:
                return False, f"Cold S3 ETag mismatch: expected {local_md5}, got {etag}"

            return True, "verified"
        except Exception as exc:  # noqa: BLE001
            logger.warning("S3ColdArchive put_and_verify failed for %s: %s", key, exc)
            return False, str(exc)

    def exists_and_matches(
        self,
        key: str,
        expected_size: int,
        expected_sha256: str | None = None,
    ) -> bool:
        try:
            clean_key = sanitize_object_key(key)
            head_resp = self._get_client().head_object(
                Bucket=self.bucket_name,
                Key=clean_key,
            )
            if int(head_resp.get("ContentLength", -1)) != expected_size:
                return False
            if expected_sha256:
                remote_meta = {
                    k.lower(): v for k, v in (head_resp.get("Metadata") or {}).items()
                }
                return remote_meta.get("sha256", "").lower() == expected_sha256.strip().lower()
            return True
        except Exception:  # noqa: BLE001
            return False

    def get_to_file(self, key: str, dest_path: Path) -> Path:
        from botocore.exceptions import BotoCoreError, ClientError

        clean_key = sanitize_object_key(key)
        dest = Path(dest_path)
        if dest.is_symlink():
            raise StorageError(f"Refusing to write to symlink destination: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._get_client().download_file(self.bucket_name, clean_key, str(dest))
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                raise ObjectNotFoundError(f"Cold S3 object not found: {clean_key}") from exc
            raise StorageError(f"Cold S3 download failed for {clean_key}: {exc}") from exc
        except BotoCoreError as exc:
            raise StorageError(f"Cold S3 download failed for {clean_key}: {exc}") from exc
        return dest

    def delete(self, key: str) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        clean_key = sanitize_object_key(key)
        try:
            self._get_client().delete_object(Bucket=self.bucket_name, Key=clean_key)
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"Cold S3 delete failed for {clean_key}: {exc}") from exc


def get_hot_storage() -> HotStorageBackend:
    """Instantiate the configured hot storage backend (local or s3)."""
    backend = getattr(settings, "STORAGE_BACKEND", "local").lower()
    if backend == "local":
        return LocalStorage()
    if backend == "s3":
        return S3Storage()
    raise StorageError(f"Unsupported STORAGE_BACKEND: {backend!r}")


def get_cold_archive() -> ColdArchiveBackend:
    """Instantiate the configured cold archive backend (local, sftp, or s3)."""
    backend = getattr(settings, "COLD_ARCHIVE_BACKEND", "local").lower()
    if backend == "local":
        return LocalColdArchive()
    if backend == "sftp":
        return SFTPColdArchive()
    if backend == "s3":
        return S3ColdArchive()
    raise StorageError(f"Unsupported COLD_ARCHIVE_BACKEND: {backend!r}")
