"""
Django settings for Virtual Pipe Organ.

Runs identically on:
  - Local dev (zero daemons: SQLite 3.46 WAL/FTS5 + LocalStorage + LocalColdArchive + ALTCHA)
  - Central VM (PostgreSQL 16/17 + S3Storage [R2/Hetzner/AWS/B2/GCS] + SFTPColdArchive/S3 + Turnstile)
"""
from __future__ import annotations

import os
from pathlib import Path

import dj_database_url
from django.db.backends.signals import connection_created
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] Override DJANGO_SECRET_KEY with >= 50 random chars in production
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "dev-insecure-change-me-in-production")
# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] Always set DJANGO_DEBUG=false in production
DEBUG = os.getenv("DJANGO_DEBUG", "true").lower() in ("1", "true", "yes", "on")
# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] Set explicit production hostnames (no localhost/127.0.0.1/testserver/*)
ALLOWED_HOSTS = [
    h.strip()
    for h in os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
    if h.strip()
]
# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] Set https:// origins only in production
CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "CSRF_TRUSTED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000"
    ).split(",")
    if o.strip()
]
SITE_NAME = os.getenv("SITE_NAME", "Virtual Pipe Organ")

# Reverse proxy & CORS configuration
TRUSTED_PROXY_COUNT = int(os.getenv("TRUSTED_PROXY_COUNT", "0"))
IMPORT_API_ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv("IMPORT_API_ALLOWED_ORIGINS", "").split(",")
    if o.strip()
]

# Ensure local data directories exist for zero-setup SQLite & local storage
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

INSTALLED_APPS = [
    "unfold",
    "unfold.contrib.filters",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Local domain apps
    "apps.core.apps.CoreConfig",
    "apps.accounts.apps.AccountsConfig",
    "apps.media_pipeline.apps.MediaPipelineConfig",
    "apps.catalog.apps.CatalogConfig",
    "apps.recordings.apps.RecordingsConfig",
    "apps.forum.apps.ForumConfig",
    "apps.interactions.apps.InteractionsConfig",
    "apps.importer.apps.ImporterConfig",
    "apps.sponsorships.apps.SponsorshipsConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.core.middleware.EnforceActiveAccountMiddleware",
    "apps.core.middleware.UserLanguageMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.core.middleware.MaintenanceAndSecurityMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.core.context_processors.site_context",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Database — SQLite WAL locally, PostgreSQL in production via DATABASE_URL
# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] SQLite fallback is for local development only
DEFAULT_DB_URL = f"sqlite:///{DATA_DIR / 'db.sqlite3'}"
DATABASES = {
    "default": dj_database_url.parse(
        os.getenv("DATABASE_URL", DEFAULT_DB_URL),
        conn_max_age=60,
    )
}
if DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3":
    DATABASES["default"].setdefault("OPTIONS", {})["timeout"] = 20


def _configure_sqlite_pragmas(sender, connection, **kwargs):
    """Enable WAL mode, normal sync, and foreign keys on SQLite connections."""
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=10000;")


connection_created.connect(_configure_sqlite_pragmas)

# Custom User Model & Authentication Backend
AUTH_USER_MODEL = "accounts.User"
AUTHENTICATION_BACKENDS = ["apps.accounts.backends.ActiveNotBannedModelBackend"]
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "recordings:home"
LOGOUT_REDIRECT_URL = "recordings:home"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en"
LANGUAGES = [
    ("en", "English"),
    ("de", "Deutsch"),
    ("fr", "Français"),
    ("nl", "Nederlands"),
    ("pl", "Polski"),
]
LOCALE_PATHS = [BASE_DIR / "locale"]
LANGUAGE_COOKIE_NAME = "vpo_language"
LANGUAGE_COOKIE_AGE = 365 * 24 * 60 * 60
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# Static files (WhiteNoise serves cleanly without extra web server config)
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
        "OPTIONS": {"location": str(DATA_DIR / "uploads_small")},
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"
        if not DEBUG
        else "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

# Small images (avatars, sample set photos) served locally or via media route
MEDIA_URL = "/media-static/"
MEDIA_ROOT = DATA_DIR / "uploads_small"
MEDIA_ROOT.mkdir(parents=True, exist_ok=True)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ==============================================================================
# Hot Storage Backend Config (Audio, MIDI, Waveforms — ALWAYS outside the DB)
# ==============================================================================
# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] Use STORAGE_BACKEND=s3 in production
STORAGE_BACKEND = os.getenv("STORAGE_BACKEND", "local").lower()  # "local" | "s3"
LOCAL_MEDIA_ROOT = Path(os.getenv("LOCAL_MEDIA_ROOT", str(DATA_DIR / "media")))
if not LOCAL_MEDIA_ROOT.is_absolute():
    LOCAL_MEDIA_ROOT = BASE_DIR / LOCAL_MEDIA_ROOT
LOCAL_MEDIA_ROOT.mkdir(parents=True, exist_ok=True)

S3_BUCKET_NAME = os.getenv("S3_BUCKET_NAME", "")
S3_ENDPOINT_URL = os.getenv("S3_ENDPOINT_URL", "") or None
S3_REGION_NAME = os.getenv("S3_REGION_NAME", "auto")
S3_ACCESS_KEY_ID = os.getenv("S3_ACCESS_KEY_ID", "")
S3_SECRET_ACCESS_KEY = os.getenv("S3_SECRET_ACCESS_KEY", "")
S3_PUBLIC_BASE_URL = os.getenv("S3_PUBLIC_BASE_URL", "").rstrip("/")
S3_ADDRESSING_STYLE = os.getenv("S3_ADDRESSING_STYLE", "virtual")

# ==============================================================================
# Cold Archive Backend Config (Lossless FLAC masters + DB Backups)
# ==============================================================================
# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] Use COLD_ARCHIVE_BACKEND=sftp or s3 in production
COLD_ARCHIVE_BACKEND = os.getenv("COLD_ARCHIVE_BACKEND", "local").lower()  # "local" | "sftp" | "s3"
LOCAL_COLD_ARCHIVE_ROOT = Path(
    os.getenv("LOCAL_COLD_ARCHIVE_ROOT", str(DATA_DIR / "cold_archive"))
)
if not LOCAL_COLD_ARCHIVE_ROOT.is_absolute():
    LOCAL_COLD_ARCHIVE_ROOT = BASE_DIR / LOCAL_COLD_ARCHIVE_ROOT
LOCAL_COLD_ARCHIVE_ROOT.mkdir(parents=True, exist_ok=True)

COLD_SFTP_HOST = os.getenv("COLD_SFTP_HOST", "")
COLD_SFTP_PORT = int(os.getenv("COLD_SFTP_PORT", "23"))
COLD_SFTP_USERNAME = os.getenv("COLD_SFTP_USERNAME", "")
COLD_SFTP_PASSWORD = os.getenv("COLD_SFTP_PASSWORD", "")
COLD_SFTP_PRIVATE_KEY_PATH = os.getenv("COLD_SFTP_PRIVATE_KEY_PATH", "")
COLD_SFTP_REMOTE_ROOT = os.getenv("COLD_SFTP_REMOTE_ROOT", "/virtual-pipe-organ-archive")
COLD_SFTP_KNOWN_HOSTS_PATH = os.getenv("COLD_SFTP_KNOWN_HOSTS_PATH", "")
COLD_SFTP_HOST_KEY_FINGERPRINT = os.getenv("COLD_SFTP_HOST_KEY_FINGERPRINT", "")
# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] Never enable AutoAddPolicy for SFTP host keys in production
COLD_SFTP_INSECURE_AUTO_ADD_HOST_KEYS = os.getenv(
    "COLD_SFTP_INSECURE_AUTO_ADD_HOST_KEYS", "false"
).lower() in ("1", "true", "yes", "on")

COLD_S3_BUCKET_NAME = os.getenv("COLD_S3_BUCKET_NAME", "")
COLD_S3_ENDPOINT_URL = os.getenv("COLD_S3_ENDPOINT_URL", "") or None
COLD_S3_REGION_NAME = os.getenv("COLD_S3_REGION_NAME", "auto")
COLD_S3_ACCESS_KEY_ID = os.getenv("COLD_S3_ACCESS_KEY_ID", "")
COLD_S3_SECRET_ACCESS_KEY = os.getenv("COLD_S3_SECRET_ACCESS_KEY", "")

# ==============================================================================
# Off-Site Database Backup Verification (Delete-Isolated / Append-Only)
# ==============================================================================
# Checked by `python manage.py check_production_safety` against the JSON
# heartbeat written by `deploy/scripts/backup_db_to_storagebox.sh`.
# Prefer a dedicated append-only sub-account / write-only backup key so the
# production VM can NEVER delete historical backups (`DB_BACKUP_APPEND_ONLY=true`).
DB_BACKUP_TARGET = (
    os.getenv("DB_BACKUP_TARGET", "")
    or os.getenv("RESTIC_REPOSITORY", "")
    or os.getenv("BORG_REPO", "")
)
DB_BACKUP_APPEND_ONLY = os.getenv("DB_BACKUP_APPEND_ONLY", "true").lower() in (
    "1",
    "true",
    "yes",
    "on",
)
DB_BACKUP_HEARTBEAT_PATH = os.getenv(
    "DB_BACKUP_HEARTBEAT_PATH", str(DATA_DIR / "db_backup_heartbeat.json")
)
DB_BACKUP_MAX_AGE_HOURS = int(os.getenv("DB_BACKUP_MAX_AGE_HOURS", "36"))

# ==============================================================================
# Audio / FFmpeg Pipeline
# ==============================================================================
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.getenv("FFPROBE_BIN", "ffprobe")
TRANSCODE_TMP_DIR = Path(os.getenv("TRANSCODE_TMP_DIR", str(DATA_DIR / "tmp_transcode")))
if not TRANSCODE_TMP_DIR.is_absolute():
    TRANSCODE_TMP_DIR = BASE_DIR / TRANSCODE_TMP_DIR
TRANSCODE_TMP_DIR.mkdir(parents=True, exist_ok=True)
TRANSCODE_FFMPEG_THREADS = int(os.getenv("TRANSCODE_FFMPEG_THREADS", "1"))

# ==============================================================================
# Anti-Bot CAPTCHA
# ==============================================================================
CAPTCHA_BACKEND = os.getenv("CAPTCHA_BACKEND", "altcha").lower()  # "altcha" | "turnstile" | "disabled"
# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] Set a distinct >= 32-char random ALTCHA_HMAC_KEY in production
ALTCHA_HMAC_KEY = os.getenv("ALTCHA_HMAC_KEY", SECRET_KEY)
ALTCHA_MAX_NUMBER = int(os.getenv("ALTCHA_MAX_NUMBER", "25000"))
TURNSTILE_SITE_KEY = os.getenv("TURNSTILE_SITE_KEY", "")
TURNSTILE_SECRET_KEY = os.getenv("TURNSTILE_SECRET_KEY", "")

# ==============================================================================
# Email Delivery (Optional Verification & Account Notifications)
# ==============================================================================
# [LOCAL/DEV ONLY — DO NOT USE IN PRODUCTION] Console backend is used only when DEBUG=True
_DEFAULT_EMAIL_BACKEND = (
    "django.core.mail.backends.console.EmailBackend"
    if DEBUG
    else "django.core.mail.backends.smtp.EmailBackend"
)
EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", _DEFAULT_EMAIL_BACKEND)
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "true").lower() in ("1", "true", "yes", "on")
EMAIL_USE_SSL = os.getenv("EMAIL_USE_SSL", "false").lower() in ("1", "true", "yes", "on")
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", f"{SITE_NAME} <noreply@virtual-pipe-organ.local>")

# ==============================================================================
# OAuth 2.0 / OIDC Login Providers (Google, GitHub, Generic OIDC)
# ==============================================================================
OAUTH_GOOGLE_CLIENT_ID = os.getenv("OAUTH_GOOGLE_CLIENT_ID", "")
OAUTH_GOOGLE_CLIENT_SECRET = os.getenv("OAUTH_GOOGLE_CLIENT_SECRET", "")

OAUTH_GITHUB_CLIENT_ID = os.getenv("OAUTH_GITHUB_CLIENT_ID", "")
OAUTH_GITHUB_CLIENT_SECRET = os.getenv("OAUTH_GITHUB_CLIENT_SECRET", "")

OAUTH_OIDC_NAME = os.getenv("OAUTH_OIDC_NAME", "SSO / OIDC")
OAUTH_OIDC_CLIENT_ID = os.getenv("OAUTH_OIDC_CLIENT_ID", "")
OAUTH_OIDC_CLIENT_SECRET = os.getenv("OAUTH_OIDC_CLIENT_SECRET", "")
OAUTH_OIDC_AUTH_URL = os.getenv("OAUTH_OIDC_AUTH_URL", "")
OAUTH_OIDC_TOKEN_URL = os.getenv("OAUTH_OIDC_TOKEN_URL", "")
OAUTH_OIDC_USERINFO_URL = os.getenv("OAUTH_OIDC_USERINFO_URL", "")

# ==============================================================================
# WebAuthn Passkeys & TOTP 2FA Encryption
# ==============================================================================
# Leave WEBAUTHN_RP_ID and WEBAUTHN_ORIGIN empty in local dev to derive from request host/scheme;
# set explicit production domain & https:// origin in production.
WEBAUTHN_RP_ID = os.getenv("WEBAUTHN_RP_ID", "")
WEBAUTHN_RP_NAME = os.getenv("WEBAUTHN_RP_NAME", SITE_NAME)
WEBAUTHN_ORIGIN = os.getenv("WEBAUTHN_ORIGIN", "")
# Optional dedicated key for encrypting TOTP secrets at rest (falls back to SECRET_KEY if unset)
TOTP_ENCRYPTION_KEY = os.getenv("TOTP_ENCRYPTION_KEY", "")

# ==============================================================================
# Community Sponsorships & Patronage Webhooks
# ==============================================================================
SPONSORSHIP_GRACE_PERIOD_DAYS = int(os.getenv("SPONSORSHIP_GRACE_PERIOD_DAYS", "7"))
SPONSORSHIP_WEBHOOK_SECRETS = {
    "opencollective": os.getenv("SPONSORSHIP_WEBHOOK_SECRET_OPENCOLLECTIVE", ""),
    "stripe": os.getenv("SPONSORSHIP_WEBHOOK_SECRET_STRIPE", ""),
    "kofi": os.getenv("SPONSORSHIP_WEBHOOK_SECRET_KOFI", ""),
    "liberapay": os.getenv("SPONSORSHIP_WEBHOOK_SECRET_LIBERAPAY", ""),
}

# ==============================================================================
# Layered On-Host AI Spam Filter (TL0 Comments & Direct Messages)
# ==============================================================================
SPAM_AI_BACKEND = os.getenv("SPAM_AI_BACKEND", "none").lower()  # "none" | "llamacpp" | "onnx"
SPAM_LLM_MODEL_PATH = os.getenv("SPAM_LLM_MODEL_PATH", "")
SPAM_LLM_THREADS = int(os.getenv("SPAM_LLM_THREADS", "2"))
SPAM_LLM_N_CTX = int(os.getenv("SPAM_LLM_N_CTX", "1024"))
SPAM_AI_THRESHOLD = float(os.getenv("SPAM_AI_THRESHOLD", "0.70"))
SPAM_HEURISTIC_THRESHOLD = float(os.getenv("SPAM_HEURISTIC_THRESHOLD", "0.75"))
SPAM_AI_CHECK_TL0_COMMENTS = os.getenv("SPAM_AI_CHECK_TL0_COMMENTS", "true").lower() in (
    "1",
    "true",
    "yes",
    "on",
)
SPAM_AI_CHECK_TL0_DMS = os.getenv("SPAM_AI_CHECK_TL0_DMS", "true").lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# ==============================================================================
# Baseline & Production HTTP / Cookie / HTTPS Security
# ==============================================================================
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
LANGUAGE_COOKIE_SECURE = False
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    LANGUAGE_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    CSRF_COOKIE_SAMESITE = "Lax"
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = "DENY"
    SECURE_HSTS_SECONDS = int(os.getenv("DJANGO_SECURE_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_SSL_REDIRECT = os.getenv("DJANGO_SECURE_SSL_REDIRECT", "true").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    SECURE_REDIRECT_EXEMPT = [r"^core/healthz/$"]

# Django Unfold Admin Styling
UNFOLD = {
    "SITE_TITLE": f"{SITE_NAME} Admin",
    "SITE_HEADER": f"{SITE_NAME} Control Panel",
    "SITE_SUBHEADER": "Virtual Pipe Organ Concert Hall & Community",
}

# Upload limit for streamed local uploads (chunked to disk, never held in RAM)
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # 10 MB for regular forms
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024   # Stream anything >2 MB to disk

# ==============================================================================
# Logging (Console + Persistent Rotating Log Files for Debugging)
# ==============================================================================
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOG_TO_FILES = os.getenv("LOG_TO_FILES", "true").lower() in ("1", "true", "yes", "on")
LOG_DIR = Path(os.getenv("LOG_DIR", str(DATA_DIR / "logs")))
if not LOG_DIR.is_absolute():
    LOG_DIR = BASE_DIR / LOG_DIR
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024)))  # 10 MB per file
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "5"))

_LOG_HANDLERS: dict = {
    "console": {
        "class": "logging.StreamHandler",
        "formatter": "standard",
    },
}
_ROOT_HANDLERS = ["console"]
_WORKER_HANDLERS = ["console"]

if LOG_TO_FILES:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _LOG_HANDLERS["app_file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(LOG_DIR / "app.log"),
            "maxBytes": LOG_MAX_BYTES,
            "backupCount": LOG_BACKUP_COUNT,
            "encoding": "utf-8",
            "formatter": "verbose",
            "level": LOG_LEVEL,
        }
        _LOG_HANDLERS["error_file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(LOG_DIR / "error.log"),
            "maxBytes": LOG_MAX_BYTES,
            "backupCount": LOG_BACKUP_COUNT,
            "encoding": "utf-8",
            "formatter": "verbose",
            "level": "ERROR",
        }
        _LOG_HANDLERS["worker_file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(LOG_DIR / "worker.log"),
            "maxBytes": LOG_MAX_BYTES,
            "backupCount": LOG_BACKUP_COUNT,
            "encoding": "utf-8",
            "formatter": "verbose",
            "level": LOG_LEVEL,
        }
        _ROOT_HANDLERS.extend(["app_file", "error_file"])
        _WORKER_HANDLERS.extend(["worker_file", "error_file"])
    except OSError:
        # Fall back cleanly to console-only if LOG_DIR is not writable (e.g. read-only build step)
        pass

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {"format": "[%(asctime)s] %(levelname)s %(name)s: %(message)s"},
        "verbose": {
            "format": "[%(asctime)s] %(levelname)s [pid:%(process)d] %(name)s (%(filename)s:%(lineno)d): %(message)s"
        },
    },
    "handlers": _LOG_HANDLERS,
    "loggers": {
        "django.request": {
            "handlers": _ROOT_HANDLERS,
            "level": "WARNING",
            "propagate": False,
        },
        "apps.media_pipeline": {
            "handlers": _WORKER_HANDLERS,
            "level": LOG_LEVEL,
            "propagate": False,
        },
    },
    "root": {"handlers": _ROOT_HANDLERS, "level": LOG_LEVEL},
}
