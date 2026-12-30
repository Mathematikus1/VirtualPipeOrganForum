"""User language activation, maintenance mode gate, and baseline HTTP security headers."""
from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth import SESSION_KEY, logout
from django.db import DatabaseError
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import translation

from apps.core.models import SiteConfig

logger = logging.getLogger(__name__)

DEFAULT_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://challenges.cloudflare.com; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https:; "
    "media-src 'self' https: blob:; "
    "frame-src https://www.youtube-nocookie.com https://challenges.cloudflare.com; "
    "connect-src 'self' https:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)

# Relaxed ONLY for Django Unfold (/admin/), whose Alpine.js UI (keyboard shortcuts modal,
# filters, dropdowns) requires 'unsafe-eval' for expression evaluation and Google Fonts.
ADMIN_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' data: https://fonts.gstatic.com; "
    "img-src 'self' data: https:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)

MAINTENANCE_EXEMPT_PREFIXES = (
    "/admin/",
    "/accounts/login/",
    "/accounts/logout/",
    "/static/",
    "/media-static/",
    "/core/altcha/",
    "/core/set-language/",
    "/core/healthz/",
)


def _is_ajax_or_api_request(request) -> bool:
    path = request.path or ""
    accept = request.headers.get("Accept") or ""
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in accept
        or path.startswith("/api/")
        or path.startswith("/importer/api/")
    )


class EnforceActiveAccountMiddleware:
    """Immediately terminate sessions for inactive, banned, or soft-deleted accounts."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        should_terminate = False
        try:
            user = getattr(request, "user", None)
            if user is not None and getattr(user, "is_authenticated", False):
                if (
                    not getattr(user, "is_active", False)
                    or getattr(user, "is_banned", False)
                    or getattr(user, "deleted_at", None) is not None
                ):
                    should_terminate = True
            elif hasattr(request, "session") and SESSION_KEY in request.session:
                # AuthenticationMiddleware resolved AnonymousUser despite a stored _auth_user_id
                # (e.g. ActiveNotBannedModelBackend rejected an inactive, banned, or soft-deleted user).
                should_terminate = True
        except DatabaseError as exc:
            logger.warning("EnforceActiveAccountMiddleware skipped due to DatabaseError: %s", exc)
            return self.get_response(request)

        if should_terminate:
            try:
                logout(request)
            except DatabaseError as exc:
                logger.warning("EnforceActiveAccountMiddleware logout failed due to DatabaseError: %s", exc)
            if _is_ajax_or_api_request(request):
                return JsonResponse(
                    {"ok": False, "error": "Account is suspended or inactive."},
                    status=403,
                )
            login_target = getattr(settings, "LOGIN_URL", "accounts:login")
            try:
                login_path = reverse(login_target)
            except NoReverseMatch:
                login_path = str(login_target)
            if request.path != login_path:
                return redirect(login_target)
        return self.get_response(request)


def resolve_request_language(request) -> str:
    """Resolve active UI language:
    1. Authenticated user's saved `preferred_language`
    2. Explicit language cookie (for guests or session override)
    3. Default to English ('en') whenever no preference data is present.
    """
    supported = {code for code, _ in getattr(settings, "LANGUAGES", [("en", "English")])}
    default_lang = getattr(settings, "LANGUAGE_CODE", "en") or "en"
    if default_lang not in supported:
        default_lang = "en"

    try:
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            user_lang = (getattr(user, "preferred_language", "") or "").strip()
            if user_lang in supported:
                return user_lang
    except DatabaseError as exc:
        logger.warning("resolve_request_language falling back due to DatabaseError: %s", exc)

    cookie_name = getattr(settings, "LANGUAGE_COOKIE_NAME", "vpo_language")
    cookie_lang = (request.COOKIES.get(cookie_name) or "").strip()
    if cookie_lang in supported:
        return cookie_lang

    return default_lang


class UserLanguageMiddleware:
    """Activate each user's chosen language, defaulting to English when no preference exists."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        lang = resolve_request_language(request)
        translation.activate(lang)
        request.LANGUAGE_CODE = lang
        try:
            response = self.get_response(request)
        finally:
            translation.deactivate()
        response.setdefault("Content-Language", lang)
        return response


class MaintenanceAndSecurityMiddleware:
    """Block non-staff requests with 503 when maintenance mode is enabled."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if self._should_show_maintenance(request):
            try:
                site_config = SiteConfig.get_solo()
            except DatabaseError:
                site_config = SiteConfig()
            response = render(
                request,
                "core/maintenance.html",
                {"site_config": site_config},
                status=503,
            )
            response["Retry-After"] = "300"
            self._apply_security_headers(response, request=request)
            return response

        response = self.get_response(request)
        self._apply_security_headers(response, request=request)
        return response

    def _should_show_maintenance(self, request) -> bool:
        path = request.path or "/"
        if any(path.startswith(prefix) for prefix in MAINTENANCE_EXEMPT_PREFIXES):
            return False

        try:
            user = getattr(request, "user", None)
            if user is not None and getattr(user, "is_authenticated", False):
                if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
                    return False
        except DatabaseError:
            return False

        try:
            config = SiteConfig.get_solo()
        except DatabaseError:
            return False
        return bool(config.maintenance_mode)

    @staticmethod
    def _apply_security_headers(response, request=None) -> None:
        response.setdefault("X-Content-Type-Options", "nosniff")
        response.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        path = (getattr(request, "path", "") or "") if request is not None else ""
        csp = ADMIN_CSP if path.startswith("/admin/") else DEFAULT_CSP
        response.setdefault("Content-Security-Policy", csp)
