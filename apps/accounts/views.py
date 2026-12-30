"""Views for authentication, musician profiles, blocking, settings, and GDPR deletion."""
from __future__ import annotations

import hmac
import json
import logging
import math
import time
import uuid
from typing import Any

from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, ProgrammingError
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _, gettext_lazy as _l
from django.views.decorators.http import require_POST

from apps.accounts.auth_services import (
    begin_passkey_authentication,
    begin_passkey_registration,
    build_oauth_authorization_url,
    complete_passkey_authentication,
    complete_passkey_registration,
    confirm_totp_setup,
    disable_totp,
    exchange_oauth_code_and_fetch_profile,
    get_configured_oauth_providers,
    get_pending_totp_setup,
    regenerate_recovery_codes,
    resolve_or_create_oauth_user,
    send_verification_email,
    start_totp_setup,
    user_can_remove_auth_method,
    verify_email_token,
    verify_user_2fa,
)
from apps.accounts.forms import (
    GDPRDeleteConfirmForm,
    LoginForm,
    ProfileEditForm,
    RegisterForm,
)
from apps.accounts.models import (
    DEFAULT_STORAGE_QUOTA_BYTES,
    SocialAccount,
    User,
    UserBlock,
    UserPasskey,
    UserTOTPDevice,
)
from apps.accounts.services import (
    _field_names,
    _find_user_fk_field,
    _get_model,
    delete_account_gdpr,
    get_owned_sample_sets,
    record_audit_log,
)

logger = logging.getLogger(__name__)

PENDING_2FA_TTL_SECONDS = 300
WEBAUTHN_CHALLENGE_TTL_SECONDS = 300
OAUTH_STATE_TTL_SECONDS = 600


def _is_valid_session_ts(raw_ts: Any, ttl_seconds: float) -> bool:
    """Safely validate a numeric epoch timestamp stored in session against a TTL."""
    try:
        ts = float(raw_ts)
    except (ValueError, TypeError):
        return False
    if not math.isfinite(ts) or ts <= 0:
        return False
    now = time.time()
    if ts > now + 300:
        return False
    return (now - ts) <= ttl_seconds


def _default_auth_backend() -> str:
    backends = getattr(
        settings,
        "AUTHENTICATION_BACKENDS",
        ["apps.accounts.backends.ActiveNotBannedModelBackend"],
    )
    return backends[0] if backends else "django.contrib.auth.backends.ModelBackend"


def _resolve_safe_next(request: HttpRequest, raw_next: str, fallback_user: User | None = None) -> str:
    if raw_next and url_has_allowed_host_and_scheme(
        url=raw_next,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return raw_next
    return _safe_redirect_target(request, fallback_user=fallback_user)


def _safe_redirect_target(request: HttpRequest, fallback_user: User | None = None) -> str:
    """Resolve ?next=... if safe, otherwise fall back to LOGIN_REDIRECT_URL or profile."""
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url

    default_target = getattr(settings, "LOGIN_REDIRECT_URL", "/")
    try:
        return reverse(default_target)
    except NoReverseMatch:
        if default_target.startswith("/"):
            return default_target
        if fallback_user is not None:
            return reverse("accounts:profile", kwargs={"username": fallback_user.username})
        return "/"


def _safe_logout_target() -> str:
    target = getattr(settings, "LOGOUT_REDIRECT_URL", "/")
    try:
        return reverse(target)
    except NoReverseMatch:
        return target if target.startswith("/") else "/"


def _get_site_config():
    SiteConfig = _get_model("core", "SiteConfig")
    if SiteConfig is not None and hasattr(SiteConfig, "get_solo"):
        try:
            return SiteConfig.get_solo()
        except Exception:
            logger.exception("Could not fetch SiteConfig.get_solo()")
    return None


def _get_default_quota_bytes(site_config) -> int:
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


def _create_approval_moderation_item(user: User) -> None:
    """Create a ModerationItem when registration_mode == 'approval'."""
    ModerationItem = _get_model("core", "ModerationItem")
    if ModerationItem is None:
        return
    try:
        ModerationItem.objects.create(
            reason=getattr(ModerationItem.Reason, "MANUAL", "manual"),
            status=getattr(ModerationItem.Status, "PENDING", "pending"),
            target_type=getattr(ModerationItem.TargetType, "USER", "user"),
            target_id=str(user.id),
            reported_by=user,
            details=f"New account registration pending moderator approval: {user.username} ({user.email})",
        )
    except Exception:
        logger.exception("Failed creating ModerationItem for registration approval of user %s", user.id)


def _resolve_dm_url(profile_user: User) -> str | None:
    """Best-effort resolution of the direct-message composer URL in apps.interactions."""
    candidates = [
        ("interactions:dm_new", {"username": profile_user.username}),
        ("interactions:dm_start", {"username": profile_user.username}),
        ("interactions:dm_compose", {"username": profile_user.username}),
        ("interactions:dm_with", {"username": profile_user.username}),
        ("interactions:message_user", {"username": profile_user.username}),
        ("interactions:dm_inbox", {}),
        ("interactions:inbox", {}),
    ]
    for name, kwargs in candidates:
        try:
            url = reverse(name, kwargs=kwargs)
            if not kwargs:
                return f"{url}?to={profile_user.username}"
            return url
        except NoReverseMatch:
            continue
    return None


def register_view(request: HttpRequest) -> HttpResponse:
    """Handle new musician registration with anti-spam and SiteConfig registration_mode."""
    if request.user.is_authenticated:
        return redirect("accounts:profile", username=request.user.username)

    site_config = _get_site_config()
    registration_mode = getattr(site_config, "registration_mode", "open") or "open"

    if registration_mode == "closed":
        status_code = 403 if request.method == "POST" else 200
        return render(
            request,
            "accounts/register.html",
            {
                "form": None,
                "registration_mode": registration_mode,
                "registration_closed": True,
            },
            status=status_code,
        )

    form = RegisterForm(request.POST or None)
    antispam_error = None

    if request.method == "POST":
        # 1. Rate limit, honeypot + timing, CAPTCHA
        try:
            from apps.core.antispam import (
                check_rate_limit,
                get_client_ip,
                validate_honeypot_and_timing,
                verify_captcha,
            )

            client_ip = get_client_ip(request)
            if not check_rate_limit("accounts:register", client_ip, limit=10, window_seconds=3600):
                antispam_error = _("Too many registration attempts from your network. Please try again later.")
            else:
                hp_ok, hp_msg = validate_honeypot_and_timing(request)
                if not hp_ok:
                    antispam_error = hp_msg or _("Automated submission detected. Please try again.")
                else:
                    cap_ok, cap_msg = verify_captcha(request)
                    if not cap_ok:
                        antispam_error = cap_msg or _("Please complete the verification challenge.")
        except ImportError:
            logger.warning("apps.core.antispam not available; skipping anti-spam checks")

        if antispam_error:
            form.add_error(None, antispam_error)
        elif form.is_valid():
            requires_approval = registration_mode == "approval"
            try:
                user = User.objects.create_user(
                    username=form.cleaned_data["username"],
                    email=form.cleaned_data["email"],
                    password=form.cleaned_data["password"],
                    is_active=not requires_approval,
                    storage_quota_bytes=_get_default_quota_bytes(site_config),
                )
            except IntegrityError:
                form.add_error(
                    None,
                    _(
                        "An account with that username or email address already exists. Please choose another."
                    ),
                )
                user = None

            if user is not None:
                record_audit_log(
                    action="account.register",
                    summary=f"Registered user {user.username} (mode={registration_mode})",
                    actor=user,
                    target=user,
                    target_type="user",
                    target_id=str(user.id),
                    details={
                        "registration_mode": registration_mode,
                        "requires_approval": requires_approval,
                    },
                    request=request,
                )

                if requires_approval:
                    _create_approval_moderation_item(user)
                    messages.info(
                        request,
                        _(
                            "Your account has been created and is awaiting moderator approval. "
                            "You will be able to sign in once approved."
                        ),
                    )
                    return redirect("accounts:login")

                auth_backends = getattr(
                    settings,
                    "AUTHENTICATION_BACKENDS",
                    ["apps.accounts.backends.ActiveNotBannedModelBackend"],
                )
                login(request, user, backend=auth_backends[0])
                try:
                    send_verification_email(user, request)
                except Exception:
                    logger.exception(
                        "Best-effort verification email failed during registration for %s", user.id
                    )
                messages.success(
                    request,
                    _(
                        "Welcome to the Concert Hall, %(username)s! We sent an optional verification link to your email address."
                    )
                    % {"username": user.username},
                )
                return redirect(_safe_redirect_target(request, fallback_user=user))

    return render(
        request,
        "accounts/register.html",
        {
            "form": form,
            "registration_mode": registration_mode,
            "registration_closed": False,
            "oauth_providers": get_configured_oauth_providers(),
        },
    )


def login_view(request: HttpRequest) -> HttpResponse:
    """Authenticate a musician by username or email address."""
    if request.user.is_authenticated:
        return redirect(_safe_redirect_target(request, fallback_user=request.user))

    form = LoginForm(request.POST or None, request=request)

    if request.method == "POST":
        rate_limited = False
        try:
            from apps.core.antispam import check_rate_limit, get_client_ip

            client_ip = get_client_ip(request)
            normalized_identifier = (request.POST.get("identifier") or "").strip().lower()
            ip_allowed = check_rate_limit("accounts:login", client_ip, limit=25, window_seconds=900)
            identifier_allowed = (
                check_rate_limit(
                    "login_identifier", normalized_identifier, limit=10, window_seconds=900
                )
                if normalized_identifier
                else True
            )
            if not ip_allowed or not identifier_allowed:
                rate_limited = True
                form.add_error(None, _("Too many sign-in attempts. Please wait a few minutes and try again."))
        except ImportError:
            pass

        if not rate_limited and form.is_valid():
            user = form.get_user()
            if user is not None:
                next_target = _safe_redirect_target(request, fallback_user=user)
                backend = getattr(user, "backend", None) or _default_auth_backend()
                if user.has_totp_2fa:
                    request.session.cycle_key()
                    request.session["_pending_2fa"] = {
                        "user_id": str(user.pk),
                        "ts": time.time(),
                        "next": next_target,
                        "backend": backend,
                    }
                    return redirect("accounts:login_2fa")

                login(request, user, backend=backend)
                messages.success(request, _("Welcome back, %(name)s.") % {"name": user.display_name})
                return redirect(next_target)

    return render(
        request,
        "accounts/login.html",
        {
            "form": form,
            "next": request.POST.get("next") or request.GET.get("next") or "",
            "oauth_providers": get_configured_oauth_providers(),
        },
    )


def login_2fa_view(request: HttpRequest) -> HttpResponse:
    """Complete sign-in by verifying a TOTP 6-digit code or single-use recovery code."""
    if request.user.is_authenticated:
        return redirect(_safe_redirect_target(request, fallback_user=request.user))

    pending = request.session.get("_pending_2fa")
    pending_user_id: uuid.UUID | None = None
    pending_valid = False
    if isinstance(pending, dict) and pending.get("user_id"):
        try:
            pending_user_id = uuid.UUID(str(pending["user_id"]))
            if _is_valid_session_ts(pending.get("ts", 0), PENDING_2FA_TTL_SECONDS):
                pending_valid = True
        except (ValueError, TypeError, ValidationError):
            pending_valid = False

    if not pending_valid or pending_user_id is None:
        request.session.pop("_pending_2fa", None)
        messages.warning(
            request,
            _("Your two-factor verification session has expired. Please sign in again."),
        )
        return redirect("accounts:login")

    pending_user = User.objects.filter(pk=pending_user_id).first()
    if (
        pending_user is None
        or not pending_user.is_active
        or pending_user.is_banned
        or pending_user.deleted_at is not None
    ):
        request.session.pop("_pending_2fa", None)
        messages.error(request, _("This account is unavailable. Please sign in again."))
        return redirect("accounts:login")

    error: str | None = None
    if request.method == "POST":
        rate_limited = False
        try:
            from apps.core.antispam import check_rate_limit, get_client_ip

            client_ip = get_client_ip(request)
            ip_ok = check_rate_limit("accounts:login_2fa_ip", client_ip, limit=10, window_seconds=900)
            user_ok = check_rate_limit(
                "accounts:login_2fa_user", str(pending_user.pk), limit=10, window_seconds=900
            )
            if not ip_ok or not user_ok:
                rate_limited = True
                error = _("Too many two-factor attempts. Please wait a few minutes and try again.")
        except ImportError:
            pass

        if not rate_limited:
            code = (request.POST.get("code") or "").strip()
            ok, method_or_reason = verify_user_2fa(pending_user, code)
            if ok:
                pending_user.refresh_from_db(fields=["is_active", "is_banned", "deleted_at"])
                if (
                    not pending_user.is_active
                    or pending_user.is_banned
                    or pending_user.deleted_at is not None
                ):
                    request.session.pop("_pending_2fa", None)
                    messages.error(request, _("This account is unavailable."))
                    return redirect("accounts:login")

                request.session.pop("_pending_2fa", None)
                backend = pending.get("backend") or _default_auth_backend()
                login(request, pending_user, backend=backend)

                record_audit_log(
                    action="account.login_2fa",
                    summary=f"Completed 2FA sign-in for {pending_user.username} via {method_or_reason}",
                    actor=pending_user,
                    target=pending_user,
                    target_type="user",
                    target_id=str(pending_user.id),
                    details={"method": method_or_reason},
                    request=request,
                )

                if method_or_reason == "recovery_code":
                    remaining = pending_user.recovery_codes.filter(used_at__isnull=True).count()
                    messages.warning(
                        request,
                        _(
                            "Signed in with a recovery code. You have %(count)d unused recovery code(s) remaining."
                        )
                        % {"count": remaining},
                    )
                else:
                    messages.success(
                        request,
                        _("Welcome back, %(name)s.") % {"name": pending_user.display_name},
                    )

                next_target = _resolve_safe_next(
                    request, str(pending.get("next") or ""), fallback_user=pending_user
                )
                return redirect(next_target)
            elif method_or_reason == "replayed":
                error = _(
                    "That authenticator code was already used. Wait for the next 30-second code or use a recovery code."
                )
            else:
                error = _("Invalid authenticator or recovery code. Please try again.")

    return render(
        request,
        "accounts/login_2fa.html",
        {
            "pending_username": pending_user.username,
            "error": error,
        },
    )


@require_POST
def logout_view(request: HttpRequest) -> HttpResponse:
    """Sign out the current user via POST."""
    if request.user.is_authenticated:
        logout(request)
        messages.info(request, _("You have been signed out."))
    return redirect(_safe_logout_target())


def profile_view(request: HttpRequest, username: str) -> HttpResponse:
    """Display a musician's profile with privacy controls, recordings, playlists, and VPO setup."""
    profile_user = get_object_or_404(User, username__iexact=username)

    is_own_profile = request.user.is_authenticated and request.user.pk == profile_user.pk
    is_moderator = request.user.is_authenticated and request.user.is_moderator

    if profile_user.deleted_at is not None and not is_moderator:
        return render(
            request,
            "accounts/profile_private.html",
            {
                "profile_user": profile_user,
                "reason": "deleted",
            },
            status=404,
        )

    if not is_own_profile and not is_moderator:
        if not request.user.is_authenticated and not profile_user.profile_public_to_guests:
            return render(
                request,
                "accounts/profile_private.html",
                {
                    "profile_user": profile_user,
                    "reason": "login_required",
                },
            )
        if request.user.is_authenticated and not profile_user.profile_public_to_logged_in:
            return render(
                request,
                "accounts/profile_private.html",
                {
                    "profile_user": profile_user,
                    "reason": "private",
                },
            )

    is_blocked = False
    is_blocked_by = False
    if request.user.is_authenticated and not is_own_profile:
        is_blocked = UserBlock.objects.filter(blocker=request.user, blocked=profile_user).exists()
        is_blocked_by = UserBlock.objects.filter(blocker=profile_user, blocked=request.user).exists()

    owned_sample_sets = get_owned_sample_sets(profile_user)

    # Fetch published recordings lazily from apps.recordings
    recordings: list[Any] = []
    Recording = _get_model("recordings", "Recording")
    if Recording is not None:
        try:
            rec_user_field = _find_user_fk_field(Recording, preferred=("uploader", "user", "author", "owner"))
            if rec_user_field:
                rec_fields = _field_names(Recording)
                filters: dict[str, Any] = {rec_user_field: profile_user}
                if "status" in rec_fields:
                    filters["status"] = "published"
                if "deleted_at" in rec_fields:
                    filters["deleted_at__isnull"] = True
                order_by = "-published_at" if "published_at" in rec_fields else (
                    "-created_at" if "created_at" in rec_fields else "-pk"
                )
                recordings = list(Recording.objects.filter(**filters).order_by(order_by)[:24])
        except (OperationalError, ProgrammingError):
            logger.exception("Could not query recordings for profile %s", profile_user.username)

    # Fetch public (or own) playlists lazily from apps.interactions or apps.recordings
    playlists: list[Any] = []
    for app_label in ("interactions", "recordings"):
        Playlist = _get_model(app_label, "Playlist")
        if Playlist is not None:
            try:
                pl_user_field = _find_user_fk_field(Playlist, preferred=("owner", "user", "author", "created_by"))
                if pl_user_field:
                    pl_fields = _field_names(Playlist)
                    filters = {pl_user_field: profile_user}
                    if "deleted_at" in pl_fields:
                        filters["deleted_at__isnull"] = True
                    if not is_own_profile and not is_moderator:
                        if "is_public" in pl_fields:
                            filters["is_public"] = True
                        elif "visibility" in pl_fields:
                            filters["visibility"] = "public"
                    order_by = "-updated_at" if "updated_at" in pl_fields else (
                        "-created_at" if "created_at" in pl_fields else "-pk"
                    )
                    playlists = list(Playlist.objects.filter(**filters).order_by(order_by)[:12])
                    break
            except (OperationalError, ProgrammingError):
                logger.exception("Could not query playlists for profile %s", profile_user.username)

    dm_url = _resolve_dm_url(profile_user) if (request.user.is_authenticated and not is_own_profile and not is_blocked and not is_blocked_by) else None

    return render(
        request,
        "accounts/profile.html",
        {
            "profile_user": profile_user,
            "is_own_profile": is_own_profile,
            "is_moderator_view": is_moderator,
            "is_blocked": is_blocked,
            "is_blocked_by": is_blocked_by,
            "owned_sample_sets": owned_sample_sets,
            "recordings": recordings,
            "playlists": playlists,
            "dm_url": dm_url,
            "show_storage_stats": is_own_profile or is_moderator,
        },
    )


@login_required
def profile_edit_view(request: HttpRequest) -> HttpResponse:
    """Allow the signed-in musician to edit their profile, VPO setup, sample sets, and privacy."""
    form = ProfileEditForm(
        request.POST or None,
        request.FILES or None,
        instance=request.user,
    )
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, _("Your profile settings have been saved."))
        return redirect("accounts:profile", username=request.user.username)

    return render(
        request,
        "accounts/profile_edit.html",
        {
            "form": form,
        },
    )


@login_required
def delete_account_view(request: HttpRequest) -> HttpResponse:
    """Irreversible GDPR account deletion confirmation workflow."""
    form = GDPRDeleteConfirmForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        delete_account_gdpr(request.user, actor=request.user, request=request)
        logout(request)
        messages.info(
            request,
            _(
                "Your account has been permanently deleted, your recordings and media files have been queued for erasure, "
                "and your forum posts have been anonymized."
            ),
        )
        return redirect(_safe_logout_target())

    return render(
        request,
        "accounts/delete_account.html",
        {
            "form": form,
        },
    )


@login_required
@require_POST
def toggle_block_view(request: HttpRequest, username: str) -> HttpResponse:
    """Toggle blocking or unblocking another musician."""
    target_user = get_object_or_404(User, username__iexact=username)

    if target_user.pk == request.user.pk:
        messages.warning(request, _("You cannot block yourself."))
        return redirect("accounts:profile", username=target_user.username)

    if target_user.deleted_at is not None:
        messages.warning(request, _("That account no longer exists."))
        return redirect(_safe_redirect_target(request, fallback_user=request.user))

    existing = UserBlock.objects.filter(blocker=request.user, blocked=target_user).first()
    if existing is not None:
        existing.delete()
        messages.info(request, _("You have unblocked %(name)s.") % {"name": target_user.display_name})
    else:
        UserBlock.objects.create(blocker=request.user, blocked=target_user)
        messages.info(request, _("You have blocked %(name)s.") % {"name": target_user.display_name})

    return redirect("accounts:profile", username=target_user.username)


# ==============================================================================
# Security Settings, Email Verification, TOTP 2FA, Passkeys, and OAuth
# ==============================================================================


def _check_reauth_rate_limit(request: HttpRequest) -> bool:
    """Enforce per-user (5/15m) and per-IP (15/15m) rate limits for sensitive re-auth actions."""
    try:
        from apps.core.antispam import check_rate_limit, get_client_ip

        user_ok = check_rate_limit(
            "accounts:reauth",
            f"user:{request.user.pk}",
            limit=5,
            window_seconds=900,
        )
        client_ip = get_client_ip(request)
        ip_ok = check_rate_limit(
            "accounts:reauth_ip",
            client_ip,
            limit=15,
            window_seconds=900,
        )
        return bool(user_ok and ip_ok)
    except ImportError:
        return True


def _verify_sensitive_reauth(user: User, request: HttpRequest) -> bool:
    """Confirm user identity via current password OR a valid 2FA TOTP/recovery code."""
    if not _check_reauth_rate_limit(request):
        request._reauth_rate_limited = True  # type: ignore[attr-defined]
        return False
    current_password = request.POST.get("current_password") or ""
    if current_password and user.has_usable_password() and user.check_password(current_password):
        return True
    totp_code = (request.POST.get("totp_code") or "").strip()
    if totp_code:
        ok, _method = verify_user_2fa(user, totp_code)
        if ok:
            return True
    return False


@login_required
def security_settings_view(request: HttpRequest) -> HttpResponse:
    """Unified account security dashboard: Email verification, TOTP 2FA, Passkeys, and OAuth."""
    user: User = request.user
    has_totp = user.has_totp_2fa
    pending_device = None
    pending_secret = ""
    pending_qr_uri = ""
    if not has_totp:
        pending_device, pending_secret, pending_qr_uri = get_pending_totp_setup(user)

    fresh_recovery_codes = request.session.pop("_fresh_recovery_codes", None)
    remaining_recovery_codes = (
        user.recovery_codes.filter(used_at__isnull=True).count() if has_totp else 0
    )

    passkeys = list(user.passkeys.all())
    passkey_items = [
        {
            "obj": pk,
            "can_remove": user_can_remove_auth_method(user, removing_passkey_id=pk.id),
        }
        for pk in passkeys
    ]

    social_accounts = list(user.social_accounts.all())
    linked_provider_ids = {sa.provider for sa in social_accounts}
    social_items = [
        {
            "obj": sa,
            "can_remove": user_can_remove_auth_method(user, removing_social_id=sa.id),
        }
        for sa in social_accounts
    ]
    available_oauth_providers = [
        p for p in get_configured_oauth_providers() if p["id"] not in linked_provider_ids
    ]

    return render(
        request,
        "accounts/security_settings.html",
        {
            "has_totp": has_totp,
            "pending_totp_device": pending_device,
            "pending_totp_secret": pending_secret,
            "pending_totp_qr_uri": pending_qr_uri,
            "fresh_recovery_codes": fresh_recovery_codes,
            "remaining_recovery_codes": remaining_recovery_codes,
            "passkey_items": passkey_items,
            "social_items": social_items,
            "available_oauth_providers": available_oauth_providers,
            "oauth_providers": get_configured_oauth_providers(),
            "has_usable_password": user.has_usable_password(),
        },
    )


@login_required
@require_POST
def send_verification_email_view(request: HttpRequest) -> HttpResponse:
    """Send or resend an optional email verification link (rate-limited 5/hour)."""
    if request.user.email_verified:
        messages.info(request, _("Your email address is already verified."))
        return redirect("accounts:security_settings")

    try:
        from apps.core.antispam import check_rate_limit

        if not check_rate_limit(
            "accounts:verify_email_send", str(request.user.pk), limit=5, window_seconds=3600
        ):
            messages.error(
                request,
                _("You have requested too many verification emails recently. Please try again later."),
            )
            return redirect("accounts:security_settings")
    except ImportError:
        pass

    token = send_verification_email(request.user, request)
    if getattr(token, "email_sent", True):
        messages.success(
            request,
            _("A verification link has been sent to %(email)s.") % {"email": request.user.email},
        )
    else:
        messages.warning(
            request,
            _(
                "We generated a verification token, but outgoing email delivery failed. Please try again later or contact an administrator."
            ),
        )
    return redirect("accounts:security_settings")


def verify_email_view(request: HttpRequest, token: str) -> HttpResponse:
    """Verify a user's email address from a single-use token link."""
    user, reason = verify_email_token(token, request=request)
    if user is not None and reason == "":
        messages.success(request, _("Your email address has been verified."))
    elif user is not None and reason == "already_verified":
        messages.info(request, _("Your email address is already verified."))
    elif reason == "expired":
        messages.error(
            request,
            _("This verification link has expired. You can request a new one from Security Settings."),
        )
    elif reason == "used":
        messages.warning(request, _("This verification link has already been used."))
    else:
        messages.error(request, _("This email verification link is invalid."))

    response = (
        redirect("accounts:security_settings")
        if request.user.is_authenticated
        else redirect("accounts:login")
    )
    response["Referrer-Policy"] = "no-referrer"
    response["Cache-Control"] = "no-store"
    return response


@login_required
@require_POST
def totp_setup_view(request: HttpRequest) -> HttpResponse:
    """Start, confirm, or cancel TOTP 2FA authenticator setup."""
    action = (request.POST.get("action") or "").strip().lower()
    if not action:
        action = "confirm" if "code" in request.POST else "start"

    if action == "cancel":
        UserTOTPDevice.objects.filter(user=request.user, is_confirmed=False).delete()
        messages.info(request, _("Two-factor authenticator setup was cancelled."))
        return redirect("accounts:security_settings")

    if action == "confirm":
        if not _check_reauth_rate_limit(request):
            messages.error(
                request,
                _("Too many verification attempts. Please wait a few minutes and try again."),
            )
            return redirect("accounts:security_settings")
        code = (request.POST.get("code") or "").strip()
        ok, recovery_codes = confirm_totp_setup(request.user, code, request=request)
        if ok:
            request.session["_fresh_recovery_codes"] = recovery_codes
            messages.success(
                request,
                _(
                    "Two-factor authentication is now enabled. Store your recovery codes somewhere safe."
                ),
            )
        else:
            messages.error(
                request,
                _("Invalid 6-digit verification code. Please check your authenticator app and try again."),
            )
        return redirect("accounts:security_settings")

    try:
        start_totp_setup(request.user)
        messages.info(
            request,
            _("Scan the QR code below with your authenticator app and enter the 6-digit code to finish setup."),
        )
    except ValueError as exc:
        messages.warning(request, str(exc))
    return redirect("accounts:security_settings")


@login_required
@require_POST
def totp_disable_view(request: HttpRequest) -> HttpResponse:
    """Disable TOTP 2FA after verifying current password or a valid TOTP/recovery code."""
    if not request.user.has_totp_2fa:
        messages.info(request, _("Two-factor authentication is not currently enabled."))
        return redirect("accounts:security_settings")

    if not _verify_sensitive_reauth(request.user, request):
        if getattr(request, "_reauth_rate_limited", False):
            messages.error(
                request,
                _("Too many verification attempts. Please wait a few minutes and try again."),
            )
        else:
            messages.error(
                request,
                _("Please confirm your current password or a valid 2FA code to disable two-factor authentication."),
            )
        return redirect("accounts:security_settings")

    disable_totp(request.user, request=request)
    messages.success(request, _("Two-factor authentication has been disabled."))
    return redirect("accounts:security_settings")


@login_required
@require_POST
def totp_regenerate_codes_view(request: HttpRequest) -> HttpResponse:
    """Regenerate 10 single-use recovery codes after re-authentication."""
    if not request.user.has_totp_2fa:
        messages.error(request, _("Enable two-factor authentication before regenerating recovery codes."))
        return redirect("accounts:security_settings")

    if not _verify_sensitive_reauth(request.user, request):
        if getattr(request, "_reauth_rate_limited", False):
            messages.error(
                request,
                _("Too many verification attempts. Please wait a few minutes and try again."),
            )
        else:
            messages.error(
                request,
                _("Please confirm your current password or a valid 2FA code to regenerate recovery codes."),
            )
        return redirect("accounts:security_settings")

    codes = regenerate_recovery_codes(request.user, request=request)
    request.session["_fresh_recovery_codes"] = codes
    messages.success(
        request,
        _("New recovery codes have been generated. Your previous codes are no longer valid."),
    )
    return redirect("accounts:security_settings")


def _parse_json_body(request: HttpRequest) -> dict[str, Any]:
    try:
        raw = request.body.decode("utf-8") if request.body else "{}"
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


@login_required
@require_POST
def passkey_register_options_view(request: HttpRequest) -> JsonResponse:
    """Return WebAuthn registration options JSON and persist challenge in session."""
    options_dict, challenge_b64 = begin_passkey_registration(request.user, request)
    request.session["_webauthn_reg"] = {
        "challenge": challenge_b64,
        "ts": time.time(),
    }
    return JsonResponse(options_dict)


@login_required
@require_POST
def passkey_register_verify_view(request: HttpRequest) -> JsonResponse:
    """Verify WebAuthn registration attestation and save the new passkey."""
    saved = request.session.pop("_webauthn_reg", None)
    if (
        not isinstance(saved, dict)
        or not saved.get("challenge")
        or not _is_valid_session_ts(saved.get("ts", 0), WEBAUTHN_CHALLENGE_TTL_SECONDS)
    ):
        return JsonResponse(
            {"ok": False, "error": _("Passkey registration session expired. Please try again.")},
            status=400,
        )

    payload = _parse_json_body(request)
    credential = payload.get("credential") if isinstance(payload.get("credential"), dict) else payload
    name = str(payload.get("name") or _("Passkey"))

    try:
        passkey = complete_passkey_registration(
            request.user,
            request,
            credential,
            str(saved["challenge"]),
            name,
        )
    except Exception as exc:
        logger.warning("Passkey registration failed for user %s: %s", request.user.id, exc)
        return JsonResponse(
            {"ok": False, "error": _("Could not verify passkey registration. Please try again.")},
            status=400,
        )

    return JsonResponse(
        {
            "ok": True,
            "passkey": {
                "id": str(passkey.id),
                "name": passkey.name,
            },
        }
    )


@login_required
@require_POST
def passkey_delete_view(request: HttpRequest, pk) -> HttpResponse:
    """Remove a registered passkey while preventing self-lockout."""
    passkey = get_object_or_404(UserPasskey, pk=pk, user=request.user)
    if not user_can_remove_auth_method(request.user, removing_passkey_id=passkey.id):
        messages.error(
            request,
            _(
                "You cannot remove your only remaining sign-in method. Set a password or add another passkey/OAuth account first."
            ),
        )
        return redirect("accounts:security_settings")

    name = passkey.name
    passkey_id = str(passkey.id)
    passkey.delete()
    record_audit_log(
        action="account.passkey_removed",
        summary=f"Removed passkey '{name}' for {request.user.username}",
        actor=request.user,
        target=request.user,
        target_type="user",
        target_id=str(request.user.id),
        details={"passkey_id": passkey_id, "name": name},
        request=request,
    )
    messages.success(request, _("Passkey '%(name)s' has been removed.") % {"name": name})
    return redirect("accounts:security_settings")


@require_POST
def passkey_login_options_view(request: HttpRequest) -> JsonResponse:
    """Return WebAuthn authentication options JSON (rate-limited)."""
    try:
        from apps.core.antispam import check_rate_limit, get_client_ip

        client_ip = get_client_ip(request)
        if not check_rate_limit("accounts:passkey_login_opts", client_ip, limit=30, window_seconds=900):
            return JsonResponse(
                {"ok": False, "error": _("Too many sign-in attempts. Please wait a few minutes.")},
                status=429,
            )
    except ImportError:
        pass

    payload = _parse_json_body(request)
    identifier = str(payload.get("identifier") or "").strip()
    next_url = str(payload.get("next") or "").strip()

    options_dict, challenge_b64 = begin_passkey_authentication(request, identifier=identifier)
    request.session["_webauthn_auth"] = {
        "challenge": challenge_b64,
        "ts": time.time(),
        "next": next_url,
    }
    return JsonResponse(options_dict)


@require_POST
def passkey_login_verify_view(request: HttpRequest) -> JsonResponse:
    """Verify WebAuthn assertion and sign the user in (rate-limited)."""
    try:
        from apps.core.antispam import check_rate_limit, get_client_ip

        client_ip = get_client_ip(request)
        if not check_rate_limit("accounts:passkey_login_verify", client_ip, limit=20, window_seconds=900):
            return JsonResponse(
                {"ok": False, "error": _("Too many sign-in attempts. Please wait a few minutes.")},
                status=429,
            )
    except ImportError:
        pass

    saved = request.session.pop("_webauthn_auth", None)
    if (
        not isinstance(saved, dict)
        or not saved.get("challenge")
        or not _is_valid_session_ts(saved.get("ts", 0), WEBAUTHN_CHALLENGE_TTL_SECONDS)
    ):
        return JsonResponse(
            {"ok": False, "error": _("Passkey sign-in session expired. Please try again.")},
            status=400,
        )

    payload = _parse_json_body(request)
    credential = payload.get("credential") if isinstance(payload.get("credential"), dict) else payload

    try:
        user = complete_passkey_authentication(request, credential, str(saved["challenge"]))
    except PermissionError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=403)
    except Exception as exc:
        logger.warning("Passkey authentication failed: %s", exc)
        return JsonResponse(
            {"ok": False, "error": _("Passkey verification failed. Please try again.")},
            status=400,
        )

    redirect_url = _resolve_safe_next(request, str(saved.get("next") or ""), fallback_user=user)
    backend = _default_auth_backend()
    if not getattr(user, "_webauthn_user_verified", False) and user.has_totp_2fa:
        request.session.cycle_key()
        request.session["_pending_2fa"] = {
            "user_id": str(user.pk),
            "ts": time.time(),
            "next": redirect_url,
            "backend": backend,
        }
        return JsonResponse({"ok": True, "redirect_url": reverse("accounts:login_2fa")})

    login(request, user, backend=backend)
    messages.success(request, _("Welcome back, %(name)s.") % {"name": user.display_name})
    return JsonResponse({"ok": True, "redirect_url": redirect_url})


def oauth_start_view(request: HttpRequest, provider: str) -> HttpResponse:
    """Begin OAuth 2.0 + PKCE authorization flow for Google, GitHub, or Generic OIDC."""
    if request.user.is_authenticated and request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    fallback = "accounts:security_settings" if request.user.is_authenticated else "accounts:login"
    try:
        auth_url, state_payload = build_oauth_authorization_url(provider, request)
    except ValueError:
        messages.error(request, _("That external sign-in provider is not configured."))
        return redirect(fallback)

    intent = "link" if request.user.is_authenticated else "login"
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    request.session["_oauth_state"] = {
        **state_payload,
        "intent": intent,
        "next": next_url,
    }
    return redirect(auth_url)


def oauth_callback_view(request: HttpRequest, provider: str) -> HttpResponse:
    """Handle OAuth 2.0 callback, verify PKCE/state, and link/sign-in/create user."""
    fallback = "accounts:security_settings" if request.user.is_authenticated else "accounts:login"
    saved = request.session.pop("_oauth_state", None)

    if request.GET.get("error"):
        messages.error(request, _("External sign-in was cancelled or denied by the provider."))
        return redirect(fallback)

    incoming_state = (request.GET.get("state") or "").strip()
    code = (request.GET.get("code") or "").strip()
    expected_intent = "link" if request.user.is_authenticated else "login"

    if (
        not isinstance(saved, dict)
        or saved.get("provider") != provider
        or saved.get("intent") != expected_intent
        or not saved.get("state")
        or not incoming_state
        or not hmac.compare_digest(str(saved["state"]), incoming_state)
        or not _is_valid_session_ts(saved.get("ts", 0), OAUTH_STATE_TTL_SECONDS)
        or not code
    ):
        messages.error(
            request,
            _("Your external sign-in session is invalid or has expired. Please try again."),
        )
        return redirect(fallback)

    try:
        profile = exchange_oauth_code_and_fetch_profile(
            provider,
            code,
            str(saved["code_verifier"]),
            str(saved["redirect_uri"]),
        )
    except Exception:
        logger.exception("OAuth token exchange / profile fetch failed for provider=%s", provider)
        messages.error(
            request,
            _("Could not complete sign-in with the external provider. Please try again."),
        )
        return redirect(fallback)

    try:
        user, outcome = resolve_or_create_oauth_user(
            provider,
            profile,
            current_user=request.user if request.user.is_authenticated else None,
            site_config=_get_site_config(),
            request=request,
        )
    except IntegrityError:
        logger.warning("IntegrityError during OAuth resolution for provider=%s", provider)
        messages.error(
            request,
            _(
                "Could not complete external sign-in because the account state changed. Please try again."
            ),
        )
        return redirect(fallback)

    if outcome == "linked":
        messages.success(request, _("External account connected successfully."))
        return redirect("accounts:security_settings")
    if outcome == "already_linked":
        messages.info(request, _("That external account is already connected to your profile."))
        return redirect("accounts:security_settings")
    if outcome == "pending_approval" and user is not None:
        _create_approval_moderation_item(user)
        messages.info(
            request,
            _(
                "Your account has been created and is awaiting moderator approval. You will be able to sign in once approved."
            ),
        )
        return redirect("accounts:login")
    if outcome in ("login", "created") and user is not None:
        next_target = _resolve_safe_next(request, str(saved.get("next") or ""), fallback_user=user)
        backend = _default_auth_backend()
        if outcome == "login" and user.has_totp_2fa:
            request.session.cycle_key()
            request.session["_pending_2fa"] = {
                "user_id": str(user.pk),
                "ts": time.time(),
                "next": next_target,
                "backend": backend,
            }
            return redirect("accounts:login_2fa")

        login(request, user, backend=backend)
        if outcome == "created":
            messages.success(
                request,
                _("Welcome to the Concert Hall, %(username)s!") % {"username": user.username},
            )
        else:
            messages.success(request, _("Welcome back, %(name)s.") % {"name": user.display_name})
        return redirect(next_target)

    error_messages = {
        "already_linked_to_another_user": _(
            "That external account is already linked to a different user."
        ),
        "existing_email_requires_login": _(
            "An account with this email address already exists. Please sign in with your password first and connect this provider from Security Settings."
        ),
        "registration_closed": _("New account registrations are currently closed."),
        "banned": _("This account has been suspended."),
        "deleted": _("This account has been deleted."),
        "inactive": _("This account is inactive or awaiting moderator approval."),
        "email_required": _("Your external provider did not share an email address."),
        "disposable_email": _("Disposable or temporary email addresses are not permitted."),
    }
    messages.error(
        request,
        error_messages.get(outcome, _("Unable to complete external sign-in.")),
    )
    return redirect(fallback)


@login_required
@require_POST
def oauth_disconnect_view(request: HttpRequest, pk) -> HttpResponse:
    """Disconnect a linked OAuth social account while preventing self-lockout."""
    social = get_object_or_404(SocialAccount, pk=pk, user=request.user)
    if not user_can_remove_auth_method(request.user, removing_social_id=social.id):
        messages.error(
            request,
            _(
                "You cannot disconnect your only remaining sign-in method. Set a password or add a passkey first."
            ),
        )
        return redirect("accounts:security_settings")

    provider_label = social.get_provider_display()
    provider_id = social.provider
    social.delete()
    record_audit_log(
        action="account.oauth_disconnected",
        summary=f"Disconnected {provider_id} account for {request.user.username}",
        actor=request.user,
        target=request.user,
        target_type="user",
        target_id=str(request.user.id),
        details={"provider": provider_id},
        request=request,
    )
    messages.success(
        request,
        _("Disconnected %(provider)s from your account.") % {"provider": provider_label},
    )
    return redirect("accounts:security_settings")
