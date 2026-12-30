"""Modular authentication & account security services:
- Optional Email Verification (SHA-256 hashed tokens, 24h expiry)
- TOTP 2FA (Fernet-encrypted secrets, local SVG QR codes via segno, replay protection, recovery codes)
- WebAuthn / FIDO2 Passkeys (registration & discoverable/hinted login via webauthn 3.x)
- OAuth 2.0 + PKCE (S256) for Google, GitHub, and Generic OIDC
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from typing import Any

import pyotp
import segno
import webauthn
from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.mail import send_mail
from django.db import models, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from apps.accounts.forms import RESERVED_USERNAMES, USERNAME_RE
from apps.accounts.models import (
    DEFAULT_STORAGE_QUOTA_BYTES,
    EmailVerificationToken,
    SocialAccount,
    User,
    UserPasskey,
    UserRecoveryCode,
    UserTOTPDevice,
)
from apps.accounts.services import record_audit_log

logger = logging.getLogger(__name__)

EMAIL_VERIFICATION_TTL_HOURS = 24
RECOVERY_CODE_COUNT = 10
OAUTH_HTTP_TIMEOUT_SECONDS = 10
MAX_OAUTH_RESPONSE_BYTES = 256 * 1024


# ==============================================================================
# 1. Optional Email Verification
# ==============================================================================


def hash_verification_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a raw verification token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def send_verification_email(user: User, request=None) -> EmailVerificationToken:
    """Create a 24h email verification token, invalidate prior unused tokens, and send email.

    SMTP errors are caught and logged cleanly so registration/settings flows never crash.
    """
    now = timezone.now()
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_verification_token(raw_token)
    expires_at = now + timedelta(hours=EMAIL_VERIFICATION_TTL_HOURS)

    with transaction.atomic():
        EmailVerificationToken.objects.filter(
            user=user,
            used_at__isnull=True,
        ).update(used_at=now)
        token = EmailVerificationToken.objects.create(
            user=user,
            email=user.email,
            token_hash=token_hash,
            expires_at=expires_at,
        )

    verify_path = reverse("accounts:verify_email", kwargs={"token": raw_token})
    verify_url = request.build_absolute_uri(verify_path) if request is not None else verify_path
    site_name = getattr(settings, "SITE_NAME", "Virtual Pipe Organ")

    body = render_to_string(
        "accounts/emails/verify_email.txt",
        {
            "user": user,
            "verify_url": verify_url,
            "site_name": site_name,
            "expiry_hours": EMAIL_VERIFICATION_TTL_HOURS,
        },
    )
    subject = f"[{site_name}] Verify your email address"
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None)

    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=from_email,
            recipient_list=[user.email],
            fail_silently=False,
        )
        token.email_sent = True  # type: ignore[attr-defined]
    except Exception:
        logger.exception("Failed sending verification email to user %s", user.id)
        token.email_sent = False  # type: ignore[attr-defined]

    return token


def verify_email_token(raw_token: str, *, request=None) -> tuple[User | None, str]:
    """Validate and atomically consume an email verification token.

    Returns ``(user, "")`` on fresh verification, ``(user, "already_verified")`` if the
    user's current email is already verified, or ``(None, reason)`` on failure.
    """
    cleaned = (raw_token or "").strip()
    if not cleaned:
        return None, "invalid"

    token_hash = hash_verification_token(cleaned)
    now = timezone.now()

    token = (
        EmailVerificationToken.objects.select_related("user")
        .filter(token_hash=token_hash)
        .first()
    )
    if token is None:
        return None, "invalid"

    user = token.user
    if user.is_banned or user.deleted_at is not None:
        return None, "account_unavailable"

    if (token.email or "").strip().lower() != (user.email or "").strip().lower():
        return None, "email_mismatch"

    if token.used_at is not None:
        if user.email_verified:
            return user, "already_verified"
        return None, "used"

    if token.expires_at <= now:
        return None, "expired"

    if user.email_verified:
        EmailVerificationToken.objects.filter(pk=token.pk, used_at__isnull=True).update(used_at=now)
        return user, "already_verified"

    with transaction.atomic():
        updated = EmailVerificationToken.objects.filter(
            pk=token.pk,
            used_at__isnull=True,
        ).update(used_at=now)
        if not updated:
            user.refresh_from_db(fields=["email_verified"])
            if user.email_verified:
                return user, "already_verified"
            return None, "used"

        user.email_verified = True
        user.email_verified_at = now
        user.save(update_fields=["email_verified", "email_verified_at"])

    record_audit_log(
        action="account.email_verified",
        summary=f"Verified email address for {user.username}",
        actor=user,
        target=user,
        target_type="user",
        target_id=str(user.id),
        details={"email_verified": True},
        request=request,
    )
    return user, ""


# ==============================================================================
# 2. TOTP 2FA & Recovery Codes
# ==============================================================================


def _get_totp_fernet() -> Fernet:
    raw_key = (getattr(settings, "TOTP_ENCRYPTION_KEY", "") or settings.SECRET_KEY).encode("utf-8")
    derived = base64.urlsafe_b64encode(hashlib.sha256(raw_key).digest())
    return Fernet(derived)


def encrypt_totp_secret(secret: str) -> str:
    return _get_totp_fernet().encrypt(secret.encode("utf-8")).decode("ascii")


def decrypt_totp_secret(secret_encrypted: str) -> str:
    return _get_totp_fernet().decrypt(secret_encrypted.encode("ascii")).decode("utf-8")


def _normalize_2fa_code(code: str) -> str:
    return re.sub(r"[\s-]+", "", (code or "").strip()).upper()


def _match_totp_timestep(
    secret: str,
    code: str,
    *,
    valid_window: int = 1,
    now_ts: float | None = None,
) -> int | None:
    """Return the matched TOTP timecode step within ``valid_window`` or None."""
    cleaned = _normalize_2fa_code(code)
    if len(cleaned) != 6 or not cleaned.isdigit():
        return None
    try:
        totp = pyotp.TOTP(secret)
        ts = time.time() if now_ts is None else now_ts
        base_tc = totp.timecode(ts)
        for offset in range(-valid_window, valid_window + 1):
            expected = totp.at(ts, counter_offset=offset)
            if hmac.compare_digest(cleaned, expected):
                return base_tc + offset
    except (ValueError, TypeError, binascii.Error):
        logger.warning("Malformed TOTP base32 secret encountered during verification")
        return None
    return None


def _build_totp_qr_svg_data_uri(user: User, secret: str) -> str:
    issuer = getattr(settings, "SITE_NAME", "Virtual Pipe Organ")
    account_name = user.email or user.username
    provisioning_uri = pyotp.TOTP(secret).provisioning_uri(
        name=account_name,
        issuer_name=issuer,
    )
    return segno.make(provisioning_uri).svg_data_uri(
        scale=5,
        dark="#1e1b18",
        light="#ffffff",
    )


def _create_recovery_codes(user: User, count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Replace all recovery codes for ``user`` and return plaintext formatted codes."""
    UserRecoveryCode.objects.filter(user=user).delete()
    plaintext_codes: list[str] = []
    rows: list[UserRecoveryCode] = []
    for _ in range(count):
        raw = secrets.token_hex(4).upper()
        formatted = f"{raw[:4]}-{raw[4:]}"
        plaintext_codes.append(formatted)
        rows.append(
            UserRecoveryCode(
                user=user,
                code_hash=make_password(_normalize_2fa_code(formatted)),
            )
        )
    UserRecoveryCode.objects.bulk_create(rows)
    return plaintext_codes


def start_totp_setup(user: User) -> tuple[UserTOTPDevice, str, str]:
    """Create or replace an unconfirmed TOTP device and return (device, secret, qr_svg_data_uri)."""
    existing = UserTOTPDevice.objects.filter(user=user).first()
    if existing is not None and existing.is_confirmed:
        raise ValueError("TOTP 2FA is already enabled. Disable it before configuring a new device.")

    secret = pyotp.random_base32()
    encrypted = encrypt_totp_secret(secret)

    with transaction.atomic():
        if existing is not None:
            existing.secret_encrypted = encrypted
            existing.is_confirmed = False
            existing.last_used_timestep = None
            existing.confirmed_at = None
            existing.last_used_at = None
            existing.save()
            device = existing
        else:
            device = UserTOTPDevice.objects.create(
                user=user,
                secret_encrypted=encrypted,
                is_confirmed=False,
            )

    qr_svg_data_uri = _build_totp_qr_svg_data_uri(user, secret)
    return device, secret, qr_svg_data_uri


def get_pending_totp_setup(user: User) -> tuple[UserTOTPDevice | None, str, str]:
    """Return existing unconfirmed TOTP device, plaintext secret, and SVG QR URI if present."""
    device = UserTOTPDevice.objects.filter(user=user, is_confirmed=False).first()
    if device is None:
        return None, "", ""
    try:
        secret = decrypt_totp_secret(device.secret_encrypted)
        qr_uri = _build_totp_qr_svg_data_uri(user, secret)
    except Exception:
        logger.exception("Could not decrypt or render pending TOTP device for user %s", user.id)
        return None, "", ""
    return device, secret, qr_uri


def confirm_totp_setup(user: User, code: str, *, request=None) -> tuple[bool, list[str]]:
    """Verify the first TOTP code, activate the device, and generate 10 recovery codes."""
    cleaned = _normalize_2fa_code(code)
    now_ts = time.time()
    now = timezone.now()

    with transaction.atomic():
        device = (
            UserTOTPDevice.objects.select_for_update()
            .filter(user=user, is_confirmed=False)
            .first()
        )
        if device is None:
            return False, []

        try:
            secret = decrypt_totp_secret(device.secret_encrypted)
        except Exception:
            logger.exception("Failed decrypting TOTP secret during confirmation for user %s", user.id)
            return False, []

        try:
            totp = pyotp.TOTP(secret)
            verified = totp.verify(cleaned, for_time=now_ts, valid_window=1)
        except (ValueError, TypeError, binascii.Error):
            logger.warning("Corrupted TOTP base32 secret during confirmation for user %s", user.id)
            return False, []

        if not verified:
            return False, []

        matched_timestep = _match_totp_timestep(secret, cleaned, valid_window=1, now_ts=now_ts)
        device.is_confirmed = True
        device.confirmed_at = now
        device.last_used_timestep = matched_timestep
        device.last_used_at = now
        device.save(
            update_fields=[
                "is_confirmed",
                "confirmed_at",
                "last_used_timestep",
                "last_used_at",
            ]
        )
        recovery_codes = _create_recovery_codes(user)

    record_audit_log(
        action="account.totp_enabled",
        summary=f"Enabled TOTP 2FA for {user.username}",
        actor=user,
        target=user,
        target_type="user",
        target_id=str(user.id),
        details={"recovery_codes_generated": len(recovery_codes)},
        request=request,
    )
    return True, recovery_codes


def verify_user_2fa(user: User, code: str) -> tuple[bool, str]:
    """Verify a TOTP code (with 30-second replay protection) or single-use recovery code.

    Returns ``(True, "totp" | "recovery_code")`` or ``(False, "replayed" | "invalid")``.
    """
    cleaned = _normalize_2fa_code(code)
    if not cleaned:
        return False, "invalid"

    # 1. Try confirmed TOTP device first for 6-digit numeric codes
    if len(cleaned) == 6 and cleaned.isdigit():
        with transaction.atomic():
            device = (
                UserTOTPDevice.objects.select_for_update()
                .filter(user=user, is_confirmed=True)
                .first()
            )
            if device is not None:
                try:
                    secret = decrypt_totp_secret(device.secret_encrypted)
                except Exception:
                    logger.exception("Failed decrypting TOTP secret for user %s", user.id)
                    return False, "invalid"

                matched_timestep = _match_totp_timestep(secret, cleaned, valid_window=1)
                if matched_timestep is not None:
                    last_step = device.last_used_timestep
                    if last_step is not None and matched_timestep <= last_step:
                        return False, "replayed"
                    device.last_used_timestep = matched_timestep
                    device.last_used_at = timezone.now()
                    device.save(update_fields=["last_used_timestep", "last_used_at"])
                    return True, "totp"

    # 2. Fallback to unused recovery codes
    with transaction.atomic():
        unused_codes = list(
            UserRecoveryCode.objects.select_for_update()
            .filter(user=user, used_at__isnull=True)
            .order_by("created_at")
        )
        for rc in unused_codes:
            if check_password(cleaned, rc.code_hash):
                updated = UserRecoveryCode.objects.filter(
                    pk=rc.pk,
                    used_at__isnull=True,
                ).update(used_at=timezone.now())
                if updated:
                    return True, "recovery_code"

    return False, "invalid"


def regenerate_recovery_codes(user: User, *, request=None) -> list[str]:
    """Regenerate 10 fresh recovery codes for a user with confirmed TOTP 2FA."""
    if not user.has_totp_2fa:
        raise ValueError("TOTP 2FA must be enabled before regenerating recovery codes.")

    with transaction.atomic():
        codes = _create_recovery_codes(user)

    record_audit_log(
        action="account.totp_recovery_regenerated",
        summary=f"Regenerated 2FA recovery codes for {user.username}",
        actor=user,
        target=user,
        target_type="user",
        target_id=str(user.id),
        details={"recovery_codes_generated": len(codes)},
        request=request,
    )
    return codes


def disable_totp(user: User, *, request=None) -> None:
    """Disable TOTP 2FA and remove all recovery codes for ``user``."""
    with transaction.atomic():
        UserTOTPDevice.objects.filter(user=user).delete()
        UserRecoveryCode.objects.filter(user=user).delete()

    record_audit_log(
        action="account.totp_disabled",
        summary=f"Disabled TOTP 2FA for {user.username}",
        actor=user,
        target=user,
        target_type="user",
        target_id=str(user.id),
        details={},
        request=request,
    )


# ==============================================================================
# 3. WebAuthn / FIDO2 Passkeys
# ==============================================================================


def get_webauthn_config(request) -> tuple[str, str, str]:
    """Resolve (rp_id, rp_name, expected_origin) from settings with local-dev request fallback."""
    rp_name = (
        getattr(settings, "WEBAUTHN_RP_NAME", "")
        or getattr(settings, "SITE_NAME", "Virtual Pipe Organ")
    )
    rp_id = (getattr(settings, "WEBAUTHN_RP_ID", "") or "").strip()
    expected_origin = (getattr(settings, "WEBAUTHN_ORIGIN", "") or "").strip().rstrip("/")

    if not rp_id or not expected_origin:
        host = request.get_host()
        scheme = request.scheme or ("https" if request.is_secure() else "http")
        parsed = urllib.parse.urlsplit(f"{scheme}://{host}")
        if not rp_id:
            rp_id = parsed.hostname or host.split(":")[0] or "localhost"
        if not expected_origin:
            expected_origin = f"{scheme}://{host}"

    return rp_id, rp_name, expected_origin


def begin_passkey_registration(user: User, request) -> tuple[dict[str, Any], str]:
    """Generate WebAuthn creation options and return (options_dict, challenge_b64url)."""
    rp_id, rp_name, _origin = get_webauthn_config(request)
    exclude_credentials: list[PublicKeyCredentialDescriptor] = []
    for pk in user.passkeys.all():
        try:
            exclude_credentials.append(
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(pk.credential_id))
            )
        except (ValueError, TypeError, binascii.Error):
            logger.warning(
                "Skipping passkey %s with malformed credential_id for user %s",
                pk.id,
                user.id,
            )
    options = webauthn.generate_registration_options(
        rp_id=rp_id,
        rp_name=rp_name,
        user_id=user.id.bytes,
        user_name=user.username,
        user_display_name=user.display_name,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
        exclude_credentials=exclude_credentials,
    )
    return json.loads(webauthn.options_to_json(options)), bytes_to_base64url(options.challenge)


def complete_passkey_registration(
    user: User,
    request,
    credential_json: dict[str, Any],
    expected_challenge_b64: str,
    name: str,
) -> UserPasskey:
    """Verify WebAuthn registration response and store a new UserPasskey."""
    rp_id, _rp_name, expected_origin = get_webauthn_config(request)
    verification = webauthn.verify_registration_response(
        credential=credential_json,
        expected_challenge=base64url_to_bytes(expected_challenge_b64),
        expected_rp_id=rp_id,
        expected_origin=expected_origin,
        require_user_presence=True,
        require_user_verification=False,
    )

    credential_id_b64 = bytes_to_base64url(verification.credential_id)
    public_key_b64 = bytes_to_base64url(verification.credential_public_key)

    raw_transports = (
        (credential_json.get("response") or {}).get("transports")
        if isinstance(credential_json, dict)
        else None
    )
    transports = (
        [str(t)[:32] for t in raw_transports if isinstance(t, str)]
        if isinstance(raw_transports, list)
        else []
    )
    clean_name = (name or "").strip()[:120] or "Passkey"

    if UserPasskey.objects.filter(credential_id=credential_id_b64).exists():
        raise ValueError("This passkey is already registered.")

    passkey = UserPasskey.objects.create(
        user=user,
        name=clean_name,
        credential_id=credential_id_b64,
        public_key=public_key_b64,
        sign_count=verification.sign_count,
        transports=transports,
        aaguid=verification.aaguid or "",
        backed_up=bool(verification.credential_backed_up),
    )

    record_audit_log(
        action="account.passkey_added",
        summary=f"Registered passkey '{clean_name}' for {user.username}",
        actor=user,
        target=user,
        target_type="user",
        target_id=str(user.id),
        details={"passkey_id": str(passkey.id), "name": clean_name},
        request=request,
    )
    return passkey


def begin_passkey_authentication(request, identifier: str = "") -> tuple[dict[str, Any], str]:
    """Generate discoverable WebAuthn authentication options without leaking account existence."""
    del identifier  # Intentionally unused: never disclose per-user credential IDs before auth.
    rp_id, _rp_name, _origin = get_webauthn_config(request)
    options = webauthn.generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=None,
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    return json.loads(webauthn.options_to_json(options)), bytes_to_base64url(options.challenge)


def complete_passkey_authentication(
    request,
    credential_json: dict[str, Any],
    expected_challenge_b64: str,
) -> User:
    """Verify WebAuthn assertion, enforce account status, update sign_count, and return User."""
    if not isinstance(credential_json, dict):
        raise ValueError("Invalid credential payload.")

    cred_id = (credential_json.get("id") or credential_json.get("rawId") or "").strip()
    if not cred_id:
        raise ValueError("Missing credential identifier.")

    rp_id, _rp_name, expected_origin = get_webauthn_config(request)

    with transaction.atomic():
        passkey = (
            UserPasskey.objects.select_for_update()
            .select_related("user")
            .filter(credential_id=cred_id)
            .first()
        )
        if passkey is None:
            raise ValueError("Passkey not recognized.")

        user = passkey.user
        if not user.is_active or user.is_banned or user.deleted_at is not None:
            raise PermissionError("This account is inactive, suspended, or deleted.")

        try:
            expected_challenge_bytes = base64url_to_bytes(expected_challenge_b64)
            public_key_bytes = base64url_to_bytes(passkey.public_key)
        except (ValueError, TypeError, binascii.Error) as exc:
            raise ValueError("Malformed passkey challenge or public key.") from exc

        verification = webauthn.verify_authentication_response(
            credential=credential_json,
            expected_challenge=expected_challenge_bytes,
            expected_rp_id=rp_id,
            expected_origin=expected_origin,
            credential_public_key=public_key_bytes,
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=False,
        )

        passkey.sign_count = verification.new_sign_count
        passkey.backed_up = bool(verification.credential_backed_up)
        passkey.last_used_at = timezone.now()
        passkey.save(update_fields=["sign_count", "backed_up", "last_used_at"])
        passkey_id_str = str(passkey.id)
        passkey_name = passkey.name
        new_sign_count = passkey.sign_count
        user_verified = bool(getattr(verification, "user_verified", False))

    user._webauthn_user_verified = user_verified  # type: ignore[attr-defined]

    record_audit_log(
        action="account.login_passkey",
        summary=f"Signed in {user.username} via passkey '{passkey_name}'",
        actor=user,
        target=user,
        target_type="user",
        target_id=str(user.id),
        details={
            "passkey_id": passkey_id_str,
            "sign_count": new_sign_count,
            "user_verified": user_verified,
        },
        request=request,
    )
    return user


# ==============================================================================
# 4. OAuth 2.0 + PKCE (S256) — Google, GitHub, Generic OIDC
# ==============================================================================


def _get_oauth_provider_config(provider: str) -> dict[str, str] | None:
    key = (provider or "").strip().lower()
    if key == SocialAccount.PROVIDER_GOOGLE:
        cid = (getattr(settings, "OAUTH_GOOGLE_CLIENT_ID", "") or "").strip()
        csec = (getattr(settings, "OAUTH_GOOGLE_CLIENT_SECRET", "") or "").strip()
        if cid and csec:
            return {
                "id": SocialAccount.PROVIDER_GOOGLE,
                "label": "Google",
                "client_id": cid,
                "client_secret": csec,
                "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
                "token_url": "https://oauth2.googleapis.com/token",
                "userinfo_url": "https://openidconnect.googleapis.com/v1/userinfo",
                "scopes": "openid email profile",
            }
    elif key == SocialAccount.PROVIDER_GITHUB:
        cid = (getattr(settings, "OAUTH_GITHUB_CLIENT_ID", "") or "").strip()
        csec = (getattr(settings, "OAUTH_GITHUB_CLIENT_SECRET", "") or "").strip()
        if cid and csec:
            return {
                "id": SocialAccount.PROVIDER_GITHUB,
                "label": "GitHub",
                "client_id": cid,
                "client_secret": csec,
                "auth_url": "https://github.com/login/oauth/authorize",
                "token_url": "https://github.com/login/oauth/access_token",
                "userinfo_url": "https://api.github.com/user",
                "emails_url": "https://api.github.com/user/emails",
                "scopes": "read:user user:email",
            }
    elif key == SocialAccount.PROVIDER_OIDC:
        cid = (getattr(settings, "OAUTH_OIDC_CLIENT_ID", "") or "").strip()
        csec = (getattr(settings, "OAUTH_OIDC_CLIENT_SECRET", "") or "").strip()
        auth_url = (getattr(settings, "OAUTH_OIDC_AUTH_URL", "") or "").strip()
        token_url = (getattr(settings, "OAUTH_OIDC_TOKEN_URL", "") or "").strip()
        userinfo_url = (getattr(settings, "OAUTH_OIDC_USERINFO_URL", "") or "").strip()
        label = (getattr(settings, "OAUTH_OIDC_NAME", "") or "SSO / OIDC").strip()
        if cid and csec and auth_url and token_url and userinfo_url:
            return {
                "id": SocialAccount.PROVIDER_OIDC,
                "label": label,
                "client_id": cid,
                "client_secret": csec,
                "auth_url": auth_url,
                "token_url": token_url,
                "userinfo_url": userinfo_url,
                "scopes": "openid email profile",
            }
    return None


def get_configured_oauth_providers() -> list[dict[str, str]]:
    """Return safe public descriptors for all configured OAuth providers."""
    providers: list[dict[str, str]] = []
    for key in (
        SocialAccount.PROVIDER_GOOGLE,
        SocialAccount.PROVIDER_GITHUB,
        SocialAccount.PROVIDER_OIDC,
    ):
        cfg = _get_oauth_provider_config(key)
        if cfg is not None:
            providers.append({"id": cfg["id"], "label": cfg["label"]})
    return providers


def build_oauth_authorization_url(provider: str, request) -> tuple[str, dict[str, Any]]:
    """Build an OAuth 2.0 + PKCE (S256) authorization URL and session state payload."""
    cfg = _get_oauth_provider_config(provider)
    if cfg is None:
        raise ValueError(f"OAuth provider '{provider}' is not configured.")

    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    redirect_uri = request.build_absolute_uri(
        reverse("accounts:oauth_callback", kwargs={"provider": cfg["id"]})
    )

    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": cfg["scopes"],
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    auth_url = f"{cfg['auth_url']}?{urllib.parse.urlencode(params)}"
    session_state = {
        "provider": cfg["id"],
        "state": state,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "ts": time.time(),
    }
    return auth_url, session_state


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all 3xx HTTP redirects to prevent SSRF and Authorization header leakage."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise ValueError(f"Redirects are not permitted for OAuth endpoints (HTTP {code}).")


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_disallowed_ip(ip.ipv4_mapped):
            return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _validate_oauth_url(url: str) -> str:
    """Validate an OAuth endpoint URL against SSRF (HTTPS-only; public IPs only in production)."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("OAuth endpoint URL is empty.")

    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").strip()
    if not hostname:
        raise ValueError("OAuth endpoint URL must include a valid hostname.")
    if parsed.username or parsed.password:
        raise ValueError("OAuth endpoint URL must not include embedded credentials.")

    debug_mode = bool(getattr(settings, "DEBUG", False))
    if scheme == "https":
        pass
    elif scheme == "http" and debug_mode and hostname.lower() in ("localhost", "127.0.0.1"):
        pass
    else:
        raise ValueError("OAuth endpoint URL must use HTTPS.")

    if not debug_mode:
        try:
            ip_literal = ipaddress.ip_address(hostname)
        except ValueError:
            ip_literal = None

        if ip_literal is not None:
            if _is_disallowed_ip(ip_literal):
                raise ValueError("OAuth endpoint URL resolves to a disallowed IP address.")
        else:
            port = parsed.port or (443 if scheme == "https" else 80)
            try:
                addrinfos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise ValueError(f"Could not resolve OAuth endpoint host '{hostname}'.") from exc
            if not addrinfos:
                raise ValueError(f"Could not resolve OAuth endpoint host '{hostname}'.")
            for info in addrinfos:
                ip_str = info[4][0]
                try:
                    ip_obj = ipaddress.ip_address(ip_str)
                except ValueError as exc:
                    raise ValueError("Invalid IP address resolved for OAuth endpoint.") from exc
                if _is_disallowed_ip(ip_obj):
                    raise ValueError("OAuth endpoint URL resolves to a disallowed IP address.")

    return cleaned


def _oauth_http_json(
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = OAUTH_HTTP_TIMEOUT_SECONDS,
) -> Any:
    validated_url = _validate_oauth_url(url)
    req_headers = {
        "Accept": "application/json",
        "User-Agent": "Virtual-Pipe-Organ-OAuth/1.0",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(validated_url, data=data, headers=req_headers)
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        _NoRedirectHandler(),
        urllib.request.HTTPSHandler(context=ctx),
    )
    with opener.open(req, timeout=timeout) as resp:
        raw_bytes = resp.read(MAX_OAUTH_RESPONSE_BYTES + 1)
    if len(raw_bytes) > MAX_OAUTH_RESPONSE_BYTES:
        raise ValueError("OAuth provider response exceeded maximum allowed size.")
    return json.loads(raw_bytes.decode("utf-8"))


def exchange_oauth_code_and_fetch_profile(
    provider: str,
    code: str,
    code_verifier: str,
    redirect_uri: str,
) -> dict[str, Any]:
    """Exchange an authorization code with PKCE verifier and fetch a normalized user profile."""
    cfg = _get_oauth_provider_config(provider)
    if cfg is None:
        raise ValueError(f"OAuth provider '{provider}' is not configured.")

    token_body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "code_verifier": code_verifier,
        }
    ).encode("utf-8")

    token_data = _oauth_http_json(
        cfg["token_url"],
        data=token_body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if not isinstance(token_data, dict) or not token_data.get("access_token"):
        err = token_data.get("error_description") or token_data.get("error") if isinstance(token_data, dict) else "unknown"
        raise ValueError(f"OAuth token exchange failed: {err}")

    access_token = str(token_data["access_token"])
    auth_headers = {"Authorization": f"Bearer {access_token}"}
    raw = _oauth_http_json(cfg["userinfo_url"], headers=auth_headers)
    if not isinstance(raw, dict):
        raise ValueError("Invalid userinfo response from OAuth provider.")

    if cfg["id"] == SocialAccount.PROVIDER_GITHUB:
        provider_uid = str(raw.get("id") or "").strip()
        email = (raw.get("email") or "").strip().lower()
        email_verified = False
        # GitHub /user does not guarantee verified email; query /user/emails
        try:
            emails_payload = _oauth_http_json(cfg["emails_url"], headers=auth_headers)
            if isinstance(emails_payload, list):
                primary_verified = next(
                    (
                        item
                        for item in emails_payload
                        if isinstance(item, dict)
                        and item.get("email")
                        and item.get("primary") is True
                        and item.get("verified") is True
                    ),
                    None,
                )
                any_verified = next(
                    (
                        item
                        for item in emails_payload
                        if isinstance(item, dict)
                        and item.get("email")
                        and item.get("verified") is True
                    ),
                    None,
                )
                chosen = primary_verified or any_verified
                if chosen is not None:
                    email = str(chosen["email"]).strip().lower()
                    email_verified = True
        except Exception:
            logger.warning("Could not fetch GitHub /user/emails; falling back to /user email")

        display_name = str(raw.get("name") or raw.get("login") or "").strip()
        username_hint = str(raw.get("login") or (email.split("@")[0] if email else "")).strip()
    else:
        provider_uid = str(raw.get("sub") or raw.get("id") or "").strip()
        email = str(raw.get("email") or "").strip().lower()
        email_verified = raw.get("email_verified") is True
        display_name = str(raw.get("name") or "").strip()
        username_hint = str(
            raw.get("preferred_username")
            or raw.get("nickname")
            or (email.split("@")[0] if email else "")
            or display_name
        ).strip()

    if not provider_uid:
        raise ValueError("OAuth provider did not return a stable user identifier.")

    return {
        "provider_uid": provider_uid,
        "email": email,
        "email_verified": email_verified,
        "display_name": display_name,
        "username_hint": username_hint,
        "raw": raw,
    }


def _generate_unique_oauth_username(hint: str, provider: str) -> str:
    """Create a valid, non-reserved, unique username matching USERNAME_RE."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (hint or "").strip())
    cleaned = re.sub(r"^[^A-Za-z0-9]+", "", cleaned)
    if len(cleaned) < 3:
        cleaned = f"{provider}_user"
    base = cleaned[:24]
    if base.lower() in RESERVED_USERNAMES or base.lower().startswith("deleted_"):
        base = f"{provider}_{base}"[:24]

    candidate = base
    for attempt in range(50):
        if (
            USERNAME_RE.match(candidate)
            and candidate.lower() not in RESERVED_USERNAMES
            and not candidate.lower().startswith("deleted_")
            and not User.objects.filter(username__iexact=candidate).exists()
        ):
            return candidate
        suffix = str(attempt + 1) if attempt < 10 else secrets.token_hex(3)
        candidate = f"{base[: max(3, 29 - len(suffix))]}_{suffix}"

    return f"u_{secrets.token_hex(6)}"


def _get_default_quota_bytes_from_config(site_config) -> int:
    if site_config is None:
        return DEFAULT_STORAGE_QUOTA_BYTES
    for attr in ("default_storage_quota_bytes", "default_user_quota_bytes", "storage_quota_bytes"):
        val = getattr(site_config, attr, None)
        if isinstance(val, int) and val > 0:
            return val
    for attr in ("default_user_quota_gb", "default_storage_quota_gb", "default_quota_gb"):
        quota_gb = getattr(site_config, attr, None)
        if isinstance(quota_gb, (int, float)) and quota_gb > 0:
            return int(quota_gb * 1024 * 1024 * 1024)
    return DEFAULT_STORAGE_QUOTA_BYTES


def resolve_or_create_oauth_user(
    provider: str,
    profile: dict[str, Any],
    *,
    current_user=None,
    site_config=None,
    request=None,
) -> tuple[User | None, str]:
    """Link, sign in, or create a user from a verified OAuth profile safely.

    Prevents pre-hijacking/account takeover by refusing auto-linking by email unless
    BOTH the OAuth email AND the existing local user's email are verified.
    """
    provider_uid = str(profile.get("provider_uid") or "").strip()
    if not provider_uid:
        return None, "missing_uid"

    email = str(profile.get("email") or "").strip().lower()
    email_verified = profile.get("email_verified") is True
    display_name = str(profile.get("display_name") or "").strip()[:200]
    raw_extra = profile.get("raw") if isinstance(profile.get("raw"), dict) else {}
    now = timezone.now()

    existing_social = (
        SocialAccount.objects.select_related("user")
        .filter(provider=provider, provider_uid=provider_uid)
        .first()
    )

    # 1. Authenticated user explicitly connecting a provider
    if current_user is not None and getattr(current_user, "is_authenticated", False):
        if existing_social is not None:
            if existing_social.user_id != current_user.id:
                return None, "already_linked_to_another_user"
            existing_social.email = email or existing_social.email
            existing_social.display_name = display_name or existing_social.display_name
            existing_social.last_login_at = now
            existing_social.save(update_fields=["email", "display_name", "last_login_at"])
            return current_user, "already_linked"

        SocialAccount.objects.create(
            user=current_user,
            provider=provider,
            provider_uid=provider_uid,
            email=email,
            display_name=display_name,
            extra_data={"sub": provider_uid, "email_verified": email_verified},
            last_login_at=now,
        )
        record_audit_log(
            action="account.oauth_linked",
            summary=f"Linked {provider} account to {current_user.username}",
            actor=current_user,
            target=current_user,
            target_type="user",
            target_id=str(current_user.id),
            details={"provider": provider},
            request=request,
        )
        return current_user, "linked"

    # 2. Existing linked SocialAccount -> sign in
    if existing_social is not None:
        user = existing_social.user
        if user.is_banned:
            return None, "banned"
        if user.deleted_at is not None:
            return None, "deleted"
        if not user.is_active:
            return None, "inactive"

        existing_social.last_login_at = now
        if email:
            existing_social.email = email
        if display_name:
            existing_social.display_name = display_name
        existing_social.save(update_fields=["email", "display_name", "last_login_at"])
        return user, "login"

    # 3. Email match with an existing account -> anti-takeover check
    if email:
        existing_user = User.objects.filter(email__iexact=email).first()
        if existing_user is not None:
            if existing_user.is_banned:
                return None, "banned"
            if existing_user.deleted_at is not None:
                return None, "deleted"
            if not existing_user.is_active:
                return None, "inactive"

            if not (email_verified and existing_user.email_verified):
                return None, "existing_email_requires_login"

            SocialAccount.objects.create(
                user=existing_user,
                provider=provider,
                provider_uid=provider_uid,
                email=email,
                display_name=display_name,
                extra_data={"sub": provider_uid, "email_verified": email_verified},
                last_login_at=now,
            )
            record_audit_log(
                action="account.oauth_auto_linked",
                summary=f"Auto-linked verified {provider} account to {existing_user.username}",
                actor=existing_user,
                target=existing_user,
                target_type="user",
                target_id=str(existing_user.id),
                details={"provider": provider},
                request=request,
            )
            return existing_user, "login"

    # 4. New user creation respecting SiteConfig.registration_mode
    registration_mode = getattr(site_config, "registration_mode", "open") or "open"
    if registration_mode == "closed":
        return None, "registration_closed"

    if not email:
        return None, "email_required"

    try:
        from apps.core.antispam import is_disposable_email

        if is_disposable_email(email):
            return None, "disposable_email"
    except ImportError:
        pass

    requires_approval = registration_mode == "approval"
    username = _generate_unique_oauth_username(
        str(profile.get("username_hint") or email.split("@")[0]),
        provider,
    )
    name_parts = display_name.split(None, 1) if display_name else []
    first_name = name_parts[0][:150] if len(name_parts) >= 1 else ""
    last_name = name_parts[1][:150] if len(name_parts) >= 2 else ""

    with transaction.atomic():
        user = User(
            username=username,
            email=email,
            first_name=first_name,
            last_name=last_name,
            is_active=not requires_approval,
            email_verified=email_verified,
            email_verified_at=now if email_verified else None,
            storage_quota_bytes=_get_default_quota_bytes_from_config(site_config),
        )
        user.set_unusable_password()
        user.save()

        SocialAccount.objects.create(
            user=user,
            provider=provider,
            provider_uid=provider_uid,
            email=email,
            display_name=display_name,
            extra_data={
                "sub": provider_uid,
                "email_verified": email_verified,
                "has_raw": bool(raw_extra),
            },
            last_login_at=now,
        )

    record_audit_log(
        action="account.oauth_register",
        summary=f"Registered user {user.username} via {provider} (mode={registration_mode})",
        actor=user,
        target=user,
        target_type="user",
        target_id=str(user.id),
        details={
            "provider": provider,
            "registration_mode": registration_mode,
            "requires_approval": requires_approval,
        },
        request=request,
    )

    if requires_approval:
        return user, "pending_approval"
    return user, "created"


def user_can_remove_auth_method(
    user: User,
    *,
    removing_passkey_id=None,
    removing_social_id=None,
) -> bool:
    """Return True if removing the specified passkey/social login will not lock the user out."""
    if user.has_usable_password():
        return True

    passkeys_qs = user.passkeys.all()
    if removing_passkey_id is not None:
        passkeys_qs = passkeys_qs.exclude(pk=removing_passkey_id)
    if passkeys_qs.exists():
        return True

    social_qs = user.social_accounts.all()
    if removing_social_id is not None:
        social_qs = social_qs.exclude(pk=removing_social_id)
    if social_qs.exists():
        return True

    return False
