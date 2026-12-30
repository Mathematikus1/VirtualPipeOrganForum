"""Production deployment safety verification command.

Usage:
    python manage.py check_production_safety [--strict] [--json] [--skip-db]
"""
from __future__ import annotations

import json
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import DatabaseError
from django.db.models import Q

from apps.core.models import SiteConfig

_SECRET_PLACEHOLDERS = ("dev-insecure", "change-me", "change_me", "placeholder")
_ALTCHA_PLACEHOLDERS = ("dev-insecure", "dev-altcha", "change-me", "change_me", "placeholder")
_BACKUP_PLACEHOLDERS = ("change_me", "change-me", "uxxxxxx", "placeholder")
_FORBIDDEN_HOSTS = {"*", "testserver", "localhost", "127.0.0.1"}
_DEMO_USERNAMES = ("admin", "curator_hans", "organist_claire")
_WEAK_PASSWORDS = ("admin12345", "organ12345", "password", "admin", "12345678")


def _contains_placeholder(value: str, markers: tuple[str, ...] = ("change_me", "change-me")) -> bool:
    lowered = (value or "").lower()
    return any(marker in lowered for marker in markers)


class Command(BaseCommand):
    help = "Verify production security, storage, CAPTCHA, proxy, and account safety settings."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--strict",
            action="store_true",
            default=False,
            help="Treat warnings (including SQLite and local storage backends) as failures.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=False,
            dest="as_json",
            help="Emit machine-readable JSON report.",
        )
        parser.add_argument(
            "--skip-db",
            action="store_true",
            default=False,
            help="Skip database queries (SiteConfig overrides and demo/weak account checks).",
        )

    def handle(self, *args, **options) -> None:
        del args
        strict: bool = bool(options.get("strict"))
        as_json: bool = bool(options.get("as_json"))
        skip_db: bool = bool(options.get("skip_db"))

        site_config = None
        if not skip_db:
            try:
                site_config = SiteConfig.get_solo()
            except DatabaseError:
                site_config = None

        checks = [
            self._check_debug_disabled(),
            self._check_secret_key_strong(),
            self._check_altcha_hmac_key(site_config),
            self._check_allowed_hosts(),
            self._check_csrf_trusted_origins(),
            self._check_https_and_cookies(),
            self._check_trusted_proxy_count(),
            self._check_database_backend(strict),
            self._check_hot_storage(strict),
            self._check_cold_archive(strict),
            self._check_db_backup_configured(strict),
            self._check_db_backup_delete_isolation(),
            self._check_captcha_enabled(site_config),
            self._check_demo_and_default_accounts(skip_db, strict),
            self._check_dotenv_permissions(),
            self._check_import_cors_origins(),
            self._check_email_backend(),
            self._check_webauthn_config(),
            self._check_oauth_config(),
            self._check_totp_encryption_key(),
        ]

        summary = {
            "pass": sum(1 for c in checks if c["status"] == "PASS"),
            "warn": sum(1 for c in checks if c["status"] == "WARN"),
            "fail": sum(1 for c in checks if c["status"] == "FAIL"),
        }
        has_failure = summary["fail"] > 0 or (strict and summary["warn"] > 0)

        if as_json:
            payload = {
                "ok": not has_failure,
                "strict": strict,
                "summary": summary,
                "checks": checks,
            }
            self.stdout.write(json.dumps(payload, indent=2))
        else:
            self._render_human_report(checks, summary, strict=strict, ok=not has_failure)

        if has_failure:
            sys.exit(1)

    @staticmethod
    def _result(
        check_id: str,
        status: str,
        message: str,
        remediation: str = "",
    ) -> dict[str, Any]:
        return {
            "id": check_id,
            "status": status,
            "message": message,
            "remediation": remediation,
        }

    @staticmethod
    def _effective_captcha_backend(site_config) -> str:
        if site_config is not None and getattr(site_config, "captcha_backend_override", ""):
            return site_config.captcha_backend_override.strip().lower()
        return str(getattr(settings, "CAPTCHA_BACKEND", "altcha") or "altcha").strip().lower()

    def _check_debug_disabled(self) -> dict[str, Any]:
        if getattr(settings, "DEBUG", False):
            return self._result(
                "debug_disabled",
                "FAIL",
                "DEBUG is True.",
                "Set DJANGO_DEBUG=false in production.",
            )
        return self._result("debug_disabled", "PASS", "DEBUG is disabled.")

    def _check_secret_key_strong(self) -> dict[str, Any]:
        secret = str(getattr(settings, "SECRET_KEY", "") or "")
        reasons: list[str] = []
        if _contains_placeholder(secret, _SECRET_PLACEHOLDERS):
            reasons.append("contains a dev/placeholder value")
        if len(secret) < 50:
            reasons.append(f"length {len(secret)} < 50")
        if len(set(secret)) < 10:
            reasons.append(f"unique character count {len(set(secret))} < 10")
        if reasons:
            return self._result(
                "secret_key_strong",
                "FAIL",
                f"SECRET_KEY is weak ({', '.join(reasons)}).",
                "Set DJANGO_SECRET_KEY to a cryptographically random string of >= 50 characters.",
            )
        return self._result("secret_key_strong", "PASS", "SECRET_KEY meets length and entropy requirements.")

    def _check_altcha_hmac_key(self, site_config) -> dict[str, Any]:
        backend = self._effective_captcha_backend(site_config)
        if backend != "altcha":
            return self._result(
                "altcha_hmac_key",
                "PASS",
                f"ALTCHA not active (effective CAPTCHA backend: {backend}).",
            )
        key = str(getattr(settings, "ALTCHA_HMAC_KEY", "") or "")
        secret = str(getattr(settings, "SECRET_KEY", "") or "")
        reasons: list[str] = []
        if not key:
            reasons.append("empty")
        elif _contains_placeholder(key, _ALTCHA_PLACEHOLDERS):
            reasons.append("contains a dev/placeholder value")
        if len(key) < 32:
            reasons.append(f"length {len(key)} < 32")
        if key and key == secret:
            reasons.append("equals SECRET_KEY")
        if reasons:
            return self._result(
                "altcha_hmac_key",
                "FAIL",
                f"ALTCHA_HMAC_KEY is unsafe ({', '.join(reasons)}).",
                "Set ALTCHA_HMAC_KEY to an independent random secret of >= 32 characters.",
            )
        return self._result("altcha_hmac_key", "PASS", "ALTCHA_HMAC_KEY is strong and distinct from SECRET_KEY.")

    def _check_allowed_hosts(self) -> dict[str, Any]:
        hosts = [str(h).strip().lower() for h in (getattr(settings, "ALLOWED_HOSTS", None) or []) if str(h).strip()]
        if not hosts:
            return self._result(
                "allowed_hosts",
                "FAIL",
                "ALLOWED_HOSTS is empty.",
                "Set DJANGO_ALLOWED_HOSTS to your production domain(s).",
            )
        bad = [h for h in hosts if h in _FORBIDDEN_HOSTS]
        if bad:
            return self._result(
                "allowed_hosts",
                "FAIL",
                f"ALLOWED_HOSTS contains disallowed/dev host(s): {', '.join(bad)}.",
                "Remove wildcard and localhost/127.0.0.1/testserver entries from DJANGO_ALLOWED_HOSTS.",
            )
        return self._result("allowed_hosts", "PASS", f"ALLOWED_HOSTS configured ({len(hosts)} host(s)).")

    def _check_csrf_trusted_origins(self) -> dict[str, Any]:
        origins = [
            str(o).strip().lower()
            for o in (getattr(settings, "CSRF_TRUSTED_ORIGINS", None) or [])
            if str(o).strip()
        ]
        if not origins:
            return self._result(
                "csrf_trusted_origins",
                "FAIL",
                "CSRF_TRUSTED_ORIGINS is empty.",
                "Set CSRF_TRUSTED_ORIGINS to explicit https:// production origin(s).",
            )
        bad = [
            o
            for o in origins
            if o.startswith("http://") or "localhost" in o or "127.0.0.1" in o
        ]
        if bad:
            return self._result(
                "csrf_trusted_origins",
                "FAIL",
                f"CSRF_TRUSTED_ORIGINS contains insecure or local origin(s): {', '.join(bad)}.",
                "Use only https:// production domains in CSRF_TRUSTED_ORIGINS.",
            )
        return self._result(
            "csrf_trusted_origins",
            "PASS",
            f"CSRF_TRUSTED_ORIGINS configured with HTTPS origins ({len(origins)}).",
        )

    def _check_https_and_cookies(self) -> dict[str, Any]:
        missing: list[str] = []
        if not getattr(settings, "SESSION_COOKIE_SECURE", False):
            missing.append("SESSION_COOKIE_SECURE")
        if not getattr(settings, "CSRF_COOKIE_SECURE", False):
            missing.append("CSRF_COOKIE_SECURE")
        if not getattr(settings, "LANGUAGE_COOKIE_SECURE", False):
            missing.append("LANGUAGE_COOKIE_SECURE")
        if not getattr(settings, "SECURE_PROXY_SSL_HEADER", None):
            missing.append("SECURE_PROXY_SSL_HEADER")

        if missing:
            return self._result(
                "https_and_cookies",
                "FAIL",
                f"Required HTTPS/cookie security setting(s) not enabled: {', '.join(missing)}.",
                "Ensure DJANGO_DEBUG=false and HTTPS cookie/proxy settings are active.",
            )

        warnings: list[str] = []
        hsts = int(getattr(settings, "SECURE_HSTS_SECONDS", 0) or 0)
        if hsts < 31536000:
            warnings.append(f"SECURE_HSTS_SECONDS={hsts} (< 31536000)")
        x_frame = str(getattr(settings, "X_FRAME_OPTIONS", "") or "").upper()
        if x_frame != "DENY":
            warnings.append(f"X_FRAME_OPTIONS={x_frame!r} (expected 'DENY')")

        if warnings:
            return self._result(
                "https_and_cookies",
                "WARN",
                f"HTTPS hardening suboptimal: {', '.join(warnings)}.",
                "Set DJANGO_SECURE_HSTS_SECONDS=31536000 and X_FRAME_OPTIONS='DENY'.",
            )
        return self._result(
            "https_and_cookies",
            "PASS",
            "Secure cookies, proxy SSL header, HSTS (>= 1 year), and X-Frame-Options=DENY are active.",
        )

    def _check_trusted_proxy_count(self) -> dict[str, Any]:
        count = int(getattr(settings, "TRUSTED_PROXY_COUNT", 0) or 0)
        if count < 1:
            return self._result(
                "trusted_proxy_count",
                "WARN",
                f"TRUSTED_PROXY_COUNT is {count}.",
                "Behind a reverse proxy (Nginx/Caddy), set TRUSTED_PROXY_COUNT=1 so rate limiting uses the real client IP.",
            )
        return self._result(
            "trusted_proxy_count",
            "PASS",
            f"TRUSTED_PROXY_COUNT={count}.",
        )

    def _check_database_backend(self, strict: bool) -> dict[str, Any]:
        db = (getattr(settings, "DATABASES", {}) or {}).get("default", {})
        engine = str(db.get("ENGINE", "") or "").lower()
        password = str(db.get("PASSWORD", "") or "")
        if _contains_placeholder(password):
            return self._result(
                "database_backend",
                "FAIL",
                "Database password contains a CHANGE_ME placeholder.",
                "Set a strong database password in DATABASE_URL.",
            )
        if "sqlite" in engine:
            return self._result(
                "database_backend",
                "FAIL" if strict else "WARN",
                "SQLite database backend is configured.",
                "Use PostgreSQL via DATABASE_URL for production deployments.",
            )
        return self._result("database_backend", "PASS", f"Production database engine configured ({engine}).")

    def _check_hot_storage(self, strict: bool) -> dict[str, Any]:
        backend = str(getattr(settings, "STORAGE_BACKEND", "local") or "local").strip().lower()
        if backend == "local":
            return self._result(
                "hot_storage",
                "FAIL" if strict else "WARN",
                "STORAGE_BACKEND is 'local'.",
                "Use STORAGE_BACKEND=s3 with object storage (R2/Hetzner/S3/B2) for production.",
            )
        if backend == "s3":
            issues: list[str] = []
            for name in ("S3_BUCKET_NAME", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"):
                val = str(getattr(settings, name, "") or "").strip()
                if not val or _contains_placeholder(val):
                    issues.append(f"{name} missing or placeholder")
            pub_url = str(getattr(settings, "S3_PUBLIC_BASE_URL", "") or "").strip().lower()
            if pub_url.startswith("http://"):
                issues.append("S3_PUBLIC_BASE_URL uses insecure http://")
            if issues:
                return self._result(
                    "hot_storage",
                    "FAIL",
                    f"S3 hot storage misconfigured: {', '.join(issues)}.",
                    "Provide valid S3 credentials, bucket name, and https:// S3_PUBLIC_BASE_URL.",
                )
            return self._result("hot_storage", "PASS", "S3 hot storage configured.")
        return self._result(
            "hot_storage",
            "FAIL",
            f"Unknown STORAGE_BACKEND: {backend!r}.",
            "Set STORAGE_BACKEND to 's3' (or 'local' for dev).",
        )

    def _check_cold_archive(self, strict: bool) -> dict[str, Any]:
        backend = str(getattr(settings, "COLD_ARCHIVE_BACKEND", "local") or "local").strip().lower()
        if backend == "local":
            return self._result(
                "cold_archive",
                "FAIL" if strict else "WARN",
                "COLD_ARCHIVE_BACKEND is 'local'.",
                "Use COLD_ARCHIVE_BACKEND=sftp or s3 for durable off-host lossless FLAC archiving.",
            )
        if backend == "sftp":
            issues: list[str] = []
            if getattr(settings, "COLD_SFTP_INSECURE_AUTO_ADD_HOST_KEYS", False):
                issues.append("COLD_SFTP_INSECURE_AUTO_ADD_HOST_KEYS is enabled")
            known_hosts = str(getattr(settings, "COLD_SFTP_KNOWN_HOSTS_PATH", "") or "").strip()
            fingerprint = str(getattr(settings, "COLD_SFTP_HOST_KEY_FINGERPRINT", "") or "").strip()
            if not known_hosts and not fingerprint:
                issues.append("neither COLD_SFTP_KNOWN_HOSTS_PATH nor COLD_SFTP_HOST_KEY_FINGERPRINT is set")
            for name in ("COLD_SFTP_HOST", "COLD_SFTP_USERNAME"):
                val = str(getattr(settings, name, "") or "").strip()
                if not val or _contains_placeholder(val):
                    issues.append(f"{name} missing or placeholder")
            for name in ("COLD_SFTP_PASSWORD", "COLD_SFTP_PRIVATE_KEY_PATH"):
                val = str(getattr(settings, name, "") or "").strip()
                if val and _contains_placeholder(val):
                    issues.append(f"{name} contains placeholder")
            if issues:
                return self._result(
                    "cold_archive",
                    "FAIL",
                    f"SFTP cold archive misconfigured: {', '.join(issues)}.",
                    "Configure pinned SFTP host keys and real credentials without placeholders.",
                )
            return self._result("cold_archive", "PASS", "SFTP cold archive configured with host-key pinning.")
        if backend == "s3":
            issues = []
            for name in ("COLD_S3_BUCKET_NAME", "COLD_S3_ACCESS_KEY_ID", "COLD_S3_SECRET_ACCESS_KEY"):
                val = str(getattr(settings, name, "") or "").strip()
                if not val or _contains_placeholder(val):
                    issues.append(f"{name} missing or placeholder")
            if issues:
                return self._result(
                    "cold_archive",
                    "FAIL",
                    f"S3 cold archive misconfigured: {', '.join(issues)}.",
                    "Provide valid COLD_S3_* credentials and bucket name.",
                )
            return self._result("cold_archive", "PASS", "S3 cold archive configured.")
        return self._result(
            "cold_archive",
            "FAIL",
            f"Unknown COLD_ARCHIVE_BACKEND: {backend!r}.",
            "Set COLD_ARCHIVE_BACKEND to 'sftp' or 's3'.",
        )

    @staticmethod
    def _resolved_db_backup_target() -> str:
        return (
            str(getattr(settings, "DB_BACKUP_TARGET", "") or "").strip()
            or str(getattr(settings, "RESTIC_REPOSITORY", "") or "").strip()
            or str(getattr(settings, "BORG_REPO", "") or "").strip()
        )

    def _check_db_backup_configured(self, strict: bool) -> dict[str, Any]:
        del strict
        target = self._resolved_db_backup_target()
        debug = bool(getattr(settings, "DEBUG", False))

        if not target:
            if debug:
                return self._result(
                    "db_backup_configured",
                    "WARN",
                    "No automated off-site main database backup target configured (local dev mode). "
                    "Set DB_BACKUP_TARGET / RESTIC_REPOSITORY / BORG_REPO for production.",
                    "Configure RESTIC_REPOSITORY, BORG_REPO, or DB_BACKUP_TARGET with an append-only off-site backup backend before production deployment.",
                )
            return self._result(
                "db_backup_configured",
                "FAIL",
                "No automated off-site main database backup target configured! "
                "Set RESTIC_REPOSITORY, BORG_REPO, or DB_BACKUP_TARGET to prevent data loss.",
                "Set RESTIC_REPOSITORY, BORG_REPO, or DB_BACKUP_TARGET and schedule deploy/scripts/backup_db_to_storagebox.sh.",
            )

        if _contains_placeholder(target, _BACKUP_PLACEHOLDERS):
            return self._result(
                "db_backup_configured",
                "FAIL",
                "Off-site main database backup target contains a placeholder value (change_me / uXXXXXX).",
                "Replace placeholder values in DB_BACKUP_TARGET / RESTIC_REPOSITORY / BORG_REPO with your real off-site backup repository.",
            )

        hb_path_setting = str(getattr(settings, "DB_BACKUP_HEARTBEAT_PATH", "") or "").strip()
        hb_path = (
            Path(hb_path_setting)
            if hb_path_setting
            else (Path(settings.BASE_DIR) / "data" / "db_backup_heartbeat.json")
        )
        if not hb_path.is_absolute():
            hb_path = Path(settings.BASE_DIR) / hb_path

        max_age_hours = int(getattr(settings, "DB_BACKUP_MAX_AGE_HOURS", 36) or 36)

        if not hb_path.is_file():
            return self._result(
                "db_backup_configured",
                "WARN",
                f"Backup target is configured, but no verified backup heartbeat exists yet at {hb_path}. "
                "Run deploy/scripts/backup_db_to_storagebox.sh once and verify the scheduled timer before launch.",
                "Run deploy/scripts/backup_db_to_storagebox.sh once and verify your nightly cron/systemd timer.",
            )

        try:
            payload = json.loads(hb_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return self._result(
                "db_backup_configured",
                "FAIL",
                f"Main database backup heartbeat is stale/invalid: could not read/parse JSON at {hb_path} ({exc}).",
                "Re-run deploy/scripts/backup_db_to_storagebox.sh and inspect backup logs.",
            )

        if not isinstance(payload, dict) or payload.get("status") != "ok":
            return self._result(
                "db_backup_configured",
                "FAIL",
                f"Main database backup heartbeat is stale/invalid: status is {payload.get('status') if isinstance(payload, dict) else 'malformed'!r} at {hb_path}.",
                "Inspect backup logs and re-run deploy/scripts/backup_db_to_storagebox.sh.",
            )

        ts_raw = str(payload.get("timestamp_utc", "") or "").strip()
        if not ts_raw:
            return self._result(
                "db_backup_configured",
                "FAIL",
                f"Main database backup heartbeat is stale/invalid: missing timestamp_utc at {hb_path}.",
                "Re-run deploy/scripts/backup_db_to_storagebox.sh to regenerate a valid heartbeat.",
            )

        try:
            ts_norm = ts_raw[:-1] + "+00:00" if ts_raw.endswith("Z") else ts_raw
            parsed_ts = datetime.fromisoformat(ts_norm)
            if parsed_ts.tzinfo is None:
                parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
        except ValueError as exc:
            return self._result(
                "db_backup_configured",
                "FAIL",
                f"Main database backup heartbeat is stale/invalid: unparseable timestamp_utc {ts_raw!r} ({exc}).",
                "Re-run deploy/scripts/backup_db_to_storagebox.sh to regenerate a valid heartbeat.",
            )

        age_hours = (datetime.now(timezone.utc) - parsed_ts).total_seconds() / 3600.0
        if age_hours > max_age_hours:
            return self._result(
                "db_backup_configured",
                "FAIL",
                f"Main database backup heartbeat is stale/invalid: last verified backup was {age_hours:.1f}h ago "
                f"(exceeds DB_BACKUP_MAX_AGE_HOURS={max_age_hours}h) at {hb_path}.",
                "Check your backup cron/systemd timer logs and run deploy/scripts/backup_db_to_storagebox.sh.",
            )

        tool = str(payload.get("backup_tool", "") or "unknown").strip()
        age_display = max(0.0, age_hours)
        return self._result(
            "db_backup_configured",
            "PASS",
            f"Verified off-site database backup heartbeat is fresh ({age_display:.1f}h old, tool={tool}, max={max_age_hours}h).",
        )

    def _check_db_backup_delete_isolation(self) -> dict[str, Any]:
        target = self._resolved_db_backup_target()
        append_only = bool(getattr(settings, "DB_BACKUP_APPEND_ONLY", True))

        if target and not append_only:
            return self._result(
                "db_backup_delete_isolation",
                "WARN",
                "DB_BACKUP_APPEND_ONLY is False: the production VM may hold delete/prune credentials over database backups. "
                "Set DB_BACKUP_APPEND_ONLY=true with an append-only Borg/Restic sub-account or S3 Object Lock write-only key.",
                "Set DB_BACKUP_APPEND_ONLY=true, use append-only/write-only credentials on the production VM, "
                "and run deploy/scripts/prune_backups_admin.sh from a separate admin workstation.",
            )

        if append_only:
            return self._result(
                "db_backup_delete_isolation",
                "PASS",
                "Database backups configured for append-only mode (no delete/prune from production VM).",
            )

        return self._result(
            "db_backup_delete_isolation",
            "WARN",
            "DB_BACKUP_APPEND_ONLY is False (no backup target configured yet). "
            "Set DB_BACKUP_APPEND_ONLY=true before enabling production database backups.",
            "Set DB_BACKUP_APPEND_ONLY=true and run retention pruning out-of-band via deploy/scripts/prune_backups_admin.sh.",
        )

    def _check_captcha_enabled(self, site_config) -> dict[str, Any]:
        backend = self._effective_captcha_backend(site_config)
        if backend == "disabled":
            return self._result(
                "captcha_enabled",
                "FAIL",
                "CAPTCHA backend is disabled.",
                "Enable 'altcha' or 'turnstile' via CAPTCHA_BACKEND and SiteConfig.",
            )
        if backend == "turnstile":
            site_key = (
                (getattr(site_config, "turnstile_site_key", "") or "").strip()
                if site_config is not None
                else ""
            ) or str(getattr(settings, "TURNSTILE_SITE_KEY", "") or "").strip()
            secret_key = (
                (getattr(site_config, "turnstile_secret_key", "") or "").strip()
                if site_config is not None
                else ""
            ) or str(getattr(settings, "TURNSTILE_SECRET_KEY", "") or "").strip()
            if (
                not site_key
                or not secret_key
                or _contains_placeholder(site_key)
                or _contains_placeholder(secret_key)
            ):
                return self._result(
                    "captcha_enabled",
                    "FAIL",
                    "Turnstile CAPTCHA is active but site/secret keys are missing or placeholder.",
                    "Set valid TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY.",
                )
            return self._result("captcha_enabled", "PASS", "Cloudflare Turnstile CAPTCHA configured.")
        if backend == "altcha":
            return self._result("captcha_enabled", "PASS", "Self-hosted ALTCHA Proof-of-Work CAPTCHA enabled.")
        return self._result(
            "captcha_enabled",
            "FAIL",
            f"Unsupported CAPTCHA backend: {backend!r}.",
            "Use 'altcha' or 'turnstile'.",
        )

    def _check_demo_and_default_accounts(self, skip_db: bool, strict: bool) -> dict[str, Any]:
        if skip_db:
            return self._result(
                "demo_and_default_accounts",
                "PASS",
                "Skipped database account audit (--skip-db).",
            )
        User = get_user_model()
        try:
            local_demo_users = list(
                User.objects.filter(
                    is_active=True,
                    email__iendswith="@virtual-pipe-organ.local",
                ).values_list("username", flat=True)
            )
            weak_pw_users: list[str] = []
            candidates = User.objects.filter(is_active=True).filter(
                Q(is_staff=True) | Q(is_superuser=True) | Q(username__in=_DEMO_USERNAMES)
            )
            for user in candidates:
                for weak_pw in _WEAK_PASSWORDS:
                    if user.check_password(weak_pw):
                        weak_pw_users.append(user.username)
                        break
        except DatabaseError as exc:
            return self._result(
                "demo_and_default_accounts",
                "FAIL" if strict else "WARN",
                f"Could not query user table: {exc}",
                "Run migrations or pass --skip-db when running without a database.",
            )

        issues: list[str] = []
        if local_demo_users:
            issues.append(f"active @virtual-pipe-organ.local account(s): {', '.join(sorted(local_demo_users))}")
        if weak_pw_users:
            issues.append(f"active account(s) with weak/demo password: {', '.join(sorted(set(weak_pw_users)))}")

        if issues:
            return self._result(
                "demo_and_default_accounts",
                "FAIL",
                "Unsafe accounts detected: " + "; ".join(issues) + ".",
                "Deactivate or delete demo accounts and rotate all staff/admin passwords immediately.",
            )
        return self._result(
            "demo_and_default_accounts",
            "PASS",
            "No active @virtual-pipe-organ.local or weak-password demo/staff accounts found.",
        )

    def _check_dotenv_permissions(self) -> dict[str, Any]:
        env_path = Path(settings.BASE_DIR) / ".env"
        if not env_path.is_file():
            return self._result("dotenv_permissions", "PASS", "No .env file present in BASE_DIR.")
        mode = stat.S_IMODE(env_path.stat().st_mode)
        if mode & 0o004:
            return self._result(
                "dotenv_permissions",
                "WARN",
                f"{env_path} is world-readable (mode {oct(mode)}).",
                "Restrict permissions: chmod 600 .env",
            )
        return self._result(
            "dotenv_permissions",
            "PASS",
            f".env permissions are not world-readable (mode {oct(mode)}).",
        )

    def _check_import_cors_origins(self) -> dict[str, Any]:
        origins = getattr(settings, "IMPORT_API_ALLOWED_ORIGINS", None) or []
        if any(str(o).strip() == "*" for o in origins):
            return self._result(
                "import_cors_origins",
                "WARN",
                "IMPORT_API_ALLOWED_ORIGINS contains wildcard '*'.",
                "Restrict IMPORT_API_ALLOWED_ORIGINS to explicit trusted origins.",
            )
        return self._result(
            "import_cors_origins",
            "PASS",
            "IMPORT_API_ALLOWED_ORIGINS does not contain wildcard '*'.",
        )

    def _check_email_backend(self) -> dict[str, Any]:
        backend = str(getattr(settings, "EMAIL_BACKEND", "") or "").strip()
        lowered = backend.lower()
        debug = bool(getattr(settings, "DEBUG", False))
        if not debug and any(dev_kw in lowered for dev_kw in ("console", "locmem", "dummy")):
            return self._result(
                "email_backend",
                "WARN",
                f"Non-delivery EMAIL_BACKEND configured in production ({backend}).",
                "Configure django.core.mail.backends.smtp.EmailBackend and SMTP credentials if sending verification emails.",
            )
        if "smtp" in lowered and not str(getattr(settings, "EMAIL_HOST", "") or "").strip():
            return self._result(
                "email_backend",
                "WARN",
                "SMTP EMAIL_BACKEND is selected without EMAIL_HOST configured.",
                "Set EMAIL_HOST, EMAIL_PORT, EMAIL_HOST_USER, EMAIL_HOST_PASSWORD, and DEFAULT_FROM_EMAIL.",
            )
        return self._result(
            "email_backend",
            "PASS",
            f"EMAIL_BACKEND configured ({backend or 'default'}).",
        )

    def _check_webauthn_config(self) -> dict[str, Any]:
        debug = bool(getattr(settings, "DEBUG", False))
        rp_id = str(getattr(settings, "WEBAUTHN_RP_ID", "") or "").strip().lower()
        origin = str(getattr(settings, "WEBAUTHN_ORIGIN", "") or "").strip().lower()

        if not debug:
            issues: list[str] = []
            if rp_id in ("localhost", "127.0.0.1"):
                issues.append(f"WEBAUTHN_RP_ID is local ({rp_id!r})")
            if origin.startswith("http://"):
                issues.append(f"WEBAUTHN_ORIGIN uses insecure http:// ({origin!r})")
            if issues:
                return self._result(
                    "webauthn_config",
                    "FAIL",
                    f"Unsafe WebAuthn passkey configuration in production: {', '.join(issues)}.",
                    "Set WEBAUTHN_RP_ID to your production domain and WEBAUTHN_ORIGIN to an https:// origin.",
                )
            if not rp_id or not origin:
                missing = []
                if not rp_id:
                    missing.append("WEBAUTHN_RP_ID")
                if not origin:
                    missing.append("WEBAUTHN_ORIGIN")
                return self._result(
                    "webauthn_config",
                    "WARN",
                    f"WebAuthn passkey setting(s) unset in production ({', '.join(missing)}; falling back to dynamic request host/scheme).",
                    "Pin explicit WEBAUTHN_RP_ID and https:// WEBAUTHN_ORIGIN in production.",
                )

        if rp_id and origin:
            return self._result(
                "webauthn_config",
                "PASS",
                "WebAuthn passkey RP ID and origin are valid for production.",
            )
        return self._result(
            "webauthn_config",
            "PASS",
            "WebAuthn passkey RP ID/origin unset (derived dynamically from request host/scheme).",
        )

    def _check_oauth_config(self) -> dict[str, Any]:
        debug = bool(getattr(settings, "DEBUG", False))
        partial: list[str] = []

        g_id = str(getattr(settings, "OAUTH_GOOGLE_CLIENT_ID", "") or "").strip()
        g_sec = str(getattr(settings, "OAUTH_GOOGLE_CLIENT_SECRET", "") or "").strip()
        if bool(g_id) != bool(g_sec):
            partial.append("google")

        gh_id = str(getattr(settings, "OAUTH_GITHUB_CLIENT_ID", "") or "").strip()
        gh_sec = str(getattr(settings, "OAUTH_GITHUB_CLIENT_SECRET", "") or "").strip()
        if bool(gh_id) != bool(gh_sec):
            partial.append("github")

        oidc_url_names = (
            "OAUTH_OIDC_AUTH_URL",
            "OAUTH_OIDC_TOKEN_URL",
            "OAUTH_OIDC_USERINFO_URL",
        )
        if not debug:
            unsafe_urls: list[str] = []
            for name in oidc_url_names:
                raw_url = str(getattr(settings, name, "") or "").strip()
                if not raw_url:
                    continue
                parsed = urlparse(raw_url)
                scheme = (parsed.scheme or "").lower()
                host = (parsed.hostname or "").lower()
                if scheme != "https" or host in ("localhost", "127.0.0.1", "::1"):
                    unsafe_urls.append(f"{name}={raw_url!r}")
            if unsafe_urls:
                return self._result(
                    "oauth_config",
                    "FAIL",
                    f"Unsafe OIDC endpoint URL(s) in production: {', '.join(unsafe_urls)}.",
                    "Use only https:// non-local URLs for OAUTH_OIDC_AUTH_URL, OAUTH_OIDC_TOKEN_URL, and OAUTH_OIDC_USERINFO_URL.",
                )

        oidc_vals = [
            str(getattr(settings, name, "") or "").strip()
            for name in (
                "OAUTH_OIDC_CLIENT_ID",
                "OAUTH_OIDC_CLIENT_SECRET",
                *oidc_url_names,
            )
        ]
        if any(oidc_vals) and not all(oidc_vals):
            partial.append("oidc")

        if partial:
            return self._result(
                "oauth_config",
                "WARN",
                f"Partially configured OAuth provider(s): {', '.join(partial)}.",
                "Set both client ID and secret (plus auth/token/userinfo URLs for OIDC) or clear unused provider variables.",
            )
        return self._result(
            "oauth_config",
            "PASS",
            "OAuth provider credentials are consistent (none partially configured).",
        )

    def _check_totp_encryption_key(self) -> dict[str, Any]:
        debug = bool(getattr(settings, "DEBUG", False))
        totp_key = str(getattr(settings, "TOTP_ENCRYPTION_KEY", "") or "").strip()
        secret = str(getattr(settings, "SECRET_KEY", "") or "").strip()

        if (
            totp_key
            and totp_key != secret
            and len(totp_key) >= 32
            and not _contains_placeholder(totp_key, _SECRET_PLACEHOLDERS)
        ):
            return self._result(
                "totp_encryption_key",
                "PASS",
                "Dedicated TOTP_ENCRYPTION_KEY (>= 32 chars, distinct from SECRET_KEY) is configured.",
            )

        if not debug:
            if not totp_key:
                reason = "unset (falling back to SECRET_KEY)"
            elif totp_key == secret:
                reason = "equals SECRET_KEY"
            elif _contains_placeholder(totp_key, _SECRET_PLACEHOLDERS):
                reason = "contains a placeholder value"
            else:
                reason = f"length {len(totp_key)} < 32"
            return self._result(
                "totp_encryption_key",
                "WARN",
                f"TOTP_ENCRYPTION_KEY is suboptimal in production ({reason}).",
                "Set a dedicated random TOTP_ENCRYPTION_KEY of >= 32 characters distinct from SECRET_KEY.",
            )

        return self._result(
            "totp_encryption_key",
            "PASS",
            "TOTP_ENCRYPTION_KEY optional in DEBUG mode (falls back to SECRET_KEY).",
        )

    def _render_human_report(
        self,
        checks: list[dict[str, Any]],
        summary: dict[str, int],
        *,
        strict: bool,
        ok: bool,
    ) -> None:
        self.stdout.write("Virtual Pipe Organ Production Safety Check")
        self.stdout.write("=" * 60)
        for item in checks:
            status = item["status"]
            if status == "PASS":
                tag = self.style.SUCCESS("[PASS]")
            elif status == "WARN":
                tag = self.style.WARNING("[WARN]")
            else:
                tag = self.style.ERROR("[FAIL]")
            self.stdout.write(f"{tag} {item['id']}: {item['message']}")
            if item["remediation"] and status != "PASS":
                self.stdout.write(f"       -> {item['remediation']}")

        self.stdout.write("-" * 60)
        summary_line = (
            f"Summary: {summary['pass']} PASS, {summary['warn']} WARN, {summary['fail']} FAIL"
            + (" (strict mode)" if strict else "")
        )
        if ok:
            self.stdout.write(self.style.SUCCESS(summary_line + " — READY"))
        else:
            self.stdout.write(self.style.ERROR(summary_line + " — NOT SAFE FOR PRODUCTION"))
