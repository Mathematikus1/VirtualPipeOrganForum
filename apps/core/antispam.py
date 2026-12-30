"""Anti-spam toolkit: ALTCHA PoW, Turnstile, honeypot/timing, rate limits, disposable emails."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone

FORM_TIMING_SALT = "vpo-form-timing"
FORM_TOKEN_MAX_AGE_SECONDS = 4 * 3600  # 4 hours
ALTCHA_TTL_SECONDS = 300  # 5 minutes
MAX_TURNSTILE_RESPONSE_BYTES = 64 * 1024

_FAIL_CLOSED_RATE_LIMIT_PREFIXES = (
    "accounts:",
    "importer:",
    "sponsorships:",
    "login",
    "register",
    "password",
    "webhook",
)

logger = logging.getLogger(__name__)

DISPOSABLE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "10minutemail.com",
        "10minutemail.net",
        "10minutemail.org",
        "burnermail.io",
        "discard.email",
        "dispostable.com",
        "emailondeck.com",
        "fakeinbox.com",
        "getairmail.com",
        "getnada.com",
        "grr.la",
        "guerrillamail.biz",
        "guerrillamail.com",
        "guerrillamail.de",
        "guerrillamail.net",
        "guerrillamail.org",
        "guerrillamailblock.com",
        "maildrop.cc",
        "mailinator.com",
        "mailinator.net",
        "mailnesia.com",
        "mintemail.com",
        "mohmal.com",
        "mytemp.email",
        "sharklasers.com",
        "spam4.me",
        "spamgourmet.com",
        "temp-mail.io",
        "temp-mail.org",
        "tempail.com",
        "tempmail.com",
        "tempmail.net",
        "tempr.email",
        "throwaway.email",
        "trashmail.com",
        "trashmail.de",
        "trashmail.net",
        "yopmail.com",
        "yopmail.fr",
        "yopmail.net",
    }
)


def _validate_ip(candidate: str | None) -> str:
    """Validate and normalize an IPv4/IPv6 address, returning '' if invalid."""
    raw = (candidate or "").strip()
    if not raw:
        return ""
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return ""


def get_client_ip(request) -> str:
    """Extract and validate client IP safely, honoring TRUSTED_PROXY_COUNT only."""
    if request is None:
        return ""

    remote_addr = _validate_ip(request.META.get("REMOTE_ADDR"))
    trusted_proxy_count = max(0, int(getattr(settings, "TRUSTED_PROXY_COUNT", 0) or 0))
    if trusted_proxy_count <= 0:
        return remote_addr

    xff = (request.META.get("HTTP_X_FORWARDED_FOR") or "").strip()
    if xff:
        parts = [part.strip() for part in xff.split(",") if part.strip()]
        if parts:
            idx = max(0, len(parts) - trusted_proxy_count)
            candidate = _validate_ip(parts[idx])
            if candidate:
                return candidate

    return remote_addr


def _altcha_hmac_key() -> bytes:
    key = getattr(settings, "ALTCHA_HMAC_KEY", None) or settings.SECRET_KEY
    return str(key).encode("utf-8")


def create_altcha_challenge() -> dict:
    """Create a self-hosted ALTCHA SHA-256 Proof-of-Work challenge with embedded expiry."""
    maxnumber = max(1, int(getattr(settings, "ALTCHA_MAX_NUMBER", 25000)))
    expires = int(time.time()) + ALTCHA_TTL_SECONDS
    salt = f"{secrets.token_hex(12)}?expires={expires}"
    number = secrets.randbelow(maxnumber + 1)
    challenge = hashlib.sha256(f"{salt}{number}".encode("utf-8")).hexdigest()
    signature = hmac.new(
        _altcha_hmac_key(),
        challenge.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "algorithm": "SHA-256",
        "challenge": challenge,
        "maxnumber": maxnumber,
        "salt": salt,
        "signature": signature,
    }


def _parse_altcha_expiry(salt: str) -> int | None:
    """Parse the required integer ?expires=<unix_ts> parameter from an ALTCHA salt."""
    if "?" not in salt:
        return None
    _, query = salt.split("?", 1)
    params = urllib.parse.parse_qs(query, keep_blank_values=False)
    values = params.get("expires")
    if not values or len(values) != 1:
        return None
    try:
        return int(values[0])
    except (ValueError, TypeError):
        return None


def verify_altcha_payload(payload_b64: str) -> bool:
    """Verify a base64-encoded JSON ALTCHA solution payload with expiry and single-use check."""
    if not payload_b64 or not isinstance(payload_b64, str):
        return False
    try:
        padded = payload_b64.strip()
        padding_needed = (-len(padded)) % 4
        if padding_needed:
            padded += "=" * padding_needed
        raw = base64.b64decode(padded.encode("ascii"), validate=False)
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError):
        return False

    if not isinstance(data, dict):
        return False

    algorithm = data.get("algorithm")
    challenge = data.get("challenge")
    number = data.get("number")
    salt = data.get("salt")
    signature = data.get("signature")

    if algorithm != "SHA-256":
        return False
    if not all(isinstance(v, str) and v for v in (challenge, salt, signature)):
        return False
    if isinstance(number, bool) or not isinstance(number, int) or number < 0:
        return False

    expires_ts = _parse_altcha_expiry(salt)
    if expires_ts is None or expires_ts < int(time.time()):
        return False

    expected_signature = hmac.new(
        _altcha_hmac_key(),
        challenge.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected_signature, signature):
        return False

    computed_challenge = hashlib.sha256(f"{salt}{number}".encode("utf-8")).hexdigest()
    if not hmac.compare_digest(computed_challenge, challenge):
        return False

    from apps.core.models import UsedAltchaChallenge

    challenge_hash = hashlib.sha256(challenge.encode("utf-8")).hexdigest()
    expires_dt = datetime.fromtimestamp(expires_ts, tz=dt_timezone.utc)
    try:
        with transaction.atomic():
            UsedAltchaChallenge.objects.create(
                challenge_hash=challenge_hash,
                expires_at=expires_dt,
            )
    except (IntegrityError, DatabaseError):
        return False

    if secrets.randbelow(20) == 0:
        try:
            UsedAltchaChallenge.objects.filter(expires_at__lt=timezone.now()).delete()
        except DatabaseError:
            pass

    return True


def _get_site_config_safe():
    from apps.core.models import SiteConfig

    try:
        return SiteConfig.get_solo()
    except DatabaseError:
        return None


def get_turnstile_site_key() -> str:
    cfg = _get_site_config_safe()
    if cfg and cfg.turnstile_site_key:
        return cfg.turnstile_site_key.strip()
    return str(getattr(settings, "TURNSTILE_SITE_KEY", "") or "").strip()


def _get_turnstile_secret_key() -> str:
    cfg = _get_site_config_safe()
    if cfg and cfg.turnstile_secret_key:
        return cfg.turnstile_secret_key.strip()
    return str(getattr(settings, "TURNSTILE_SECRET_KEY", "") or "").strip()


def verify_turnstile(token: str, remote_ip: str | None = None) -> bool:
    """Verify a Cloudflare Turnstile response token via siteverify API."""
    secret = _get_turnstile_secret_key()
    if not token or not secret:
        return False

    payload = {
        "secret": secret,
        "response": token,
    }
    if remote_ip:
        payload["remoteip"] = remote_ip

    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        "https://challenges.cloudflare.com/turnstile/v0/siteverify",
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read(MAX_TURNSTILE_RESPONSE_BYTES + 1)
            if len(raw) > MAX_TURNSTILE_RESPONSE_BYTES:
                logger.warning(
                    "Turnstile siteverify response exceeded %d bytes",
                    MAX_TURNSTILE_RESPONSE_BYTES,
                )
                return False
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                return False
            return bool(body.get("success", False))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError, UnicodeDecodeError):
        return False


def active_captcha_backend() -> str:
    """Return active CAPTCHA backend: 'altcha', 'turnstile', or 'disabled'."""
    cfg = _get_site_config_safe()
    if cfg and cfg.captcha_backend_override:
        return cfg.captcha_backend_override.strip().lower()
    return str(getattr(settings, "CAPTCHA_BACKEND", "altcha")).strip().lower()


def verify_captcha(request) -> tuple[bool, str]:
    """Dispatch CAPTCHA verification to the active backend."""
    backend = active_captcha_backend()
    if backend == "disabled":
        return True, ""

    if backend == "altcha":
        payload = (request.POST.get("altcha") or "").strip()
        if verify_altcha_payload(payload):
            return True, ""
        return (
            False,
            "Anti-bot verification did not complete. Please wait a moment and try again.",
        )

    if backend == "turnstile":
        token = (request.POST.get("cf-turnstile-response") or "").strip()
        if verify_turnstile(token, get_client_ip(request)):
            return True, ""
        return False, "CAPTCHA verification failed. Please complete the challenge and retry."

    return False, "CAPTCHA backend is misconfigured."


def generate_form_token() -> str:
    """Generate a signed timestamp token embedded into HTML forms."""
    signer = TimestampSigner(salt=FORM_TIMING_SALT)
    payload = f"{time.time():.3f}:{secrets.token_hex(6)}"
    return signer.sign(payload)


def validate_honeypot_and_timing(request, min_seconds: float = 1.5) -> tuple[bool, str]:
    """Reject filled honeypot fields and suspiciously instant form submissions."""
    honeypot_val = (request.POST.get("website_url") or "").strip()
    if honeypot_val:
        return False, "Submission rejected by anti-spam filter."

    if min_seconds <= 0:
        return True, ""

    if getattr(settings, "DEBUG", False) and request.META.get("HTTP_X_TEST_BYPASS_TIMING") == "1":
        return True, ""

    token = (request.POST.get("_form_token") or "").strip()
    if not token:
        return False, "Missing form security token. Please reload the page and try again."

    signer = TimestampSigner(salt=FORM_TIMING_SALT)
    try:
        unsigned = signer.unsign(token, max_age=FORM_TOKEN_MAX_AGE_SECONDS)
        issued_at_str = unsigned.split(":", 1)[0]
        issued_at = float(issued_at_str)
    except SignatureExpired:
        return False, "This form session expired. Please reload the page and submit again."
    except (BadSignature, ValueError):
        return False, "Invalid form security token. Please reload the page and try again."

    elapsed = time.time() - issued_at
    if elapsed < min_seconds:
        return False, "Form submitted too quickly. Please pause a moment and try again."

    return True, ""


def check_rate_limit(scope: str, identifier: str, limit: int, window_seconds: int) -> bool:
    """Check and record a sliding-window rate-limit event.

    Returns ``True`` if allowed, ``False`` if the rate limit is exceeded.
    """
    from apps.core.models import RateLimitEvent

    key = f"{scope}:{identifier}"
    now = timezone.now()
    cutoff = now - timedelta(seconds=window_seconds)

    try:
        RateLimitEvent.objects.filter(key=key, created_at__lt=cutoff).delete()
        recent_count = RateLimitEvent.objects.filter(key=key, created_at__gte=cutoff).count()
        if recent_count >= limit:
            return False

        RateLimitEvent.objects.create(key=key)
        return True
    except DatabaseError as exc:
        logger.warning("Rate limit DB error for scope=%s: %s", scope, exc)
        normalized_scope = (scope or "").strip().lower()
        if normalized_scope.startswith(_FAIL_CLOSED_RATE_LIMIT_PREFIXES):
            return False
        return True


def is_disposable_email(email: str) -> bool:
    """Return True if the email address uses a known throwaway/disposable domain."""
    if not email or "@" not in email:
        return False
    domain = email.rsplit("@", 1)[-1].strip().lower().rstrip(".")
    if not domain:
        return False
    if domain in DISPOSABLE_EMAIL_DOMAINS:
        return True
    parts = domain.split(".")
    for idx in range(1, len(parts) - 1):
        parent = ".".join(parts[idx:])
        if parent in DISPOSABLE_EMAIL_DOMAINS:
            return True
    return False
