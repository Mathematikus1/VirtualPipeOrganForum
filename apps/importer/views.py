"""Web views for the Personal Import Token & Contrebombarde Migration Dashboard."""
from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.core.antispam import check_rate_limit
from apps.core.models import AuditLog, SiteConfig
from apps.importer.models import ImportToken
from apps.recordings.models import Recording

ALLOWED_TTL_HOURS = (6, 24, 72)
MAX_ACTIVE_TOKENS_PER_USER = 10
SESSION_NEW_TOKEN_KEY = "importer_new_raw_token"
SESSION_NEW_TOKEN_NAME_KEY = "importer_new_token_name"
SESSION_NEW_TOKEN_EXPIRES_KEY = "importer_new_token_expires"


@login_required
@require_GET
def dashboard(request: HttpRequest) -> HttpResponse:
    """Render the self-service Contrebombarde migration dashboard and token manager."""
    user = request.user
    if getattr(user, "is_banned", False) or getattr(user, "deleted_at", None) is not None:
        raise PermissionDenied(_("Your account cannot use the migration importer."))

    new_token = request.session.pop(SESSION_NEW_TOKEN_KEY, None)
    new_token_name = request.session.pop(SESSION_NEW_TOKEN_NAME_KEY, None)
    new_token_expires = request.session.pop(SESSION_NEW_TOKEN_EXPIRES_KEY, None)

    tokens = list(ImportToken.objects.filter(user=user).order_by("-created_at")[:50])

    imported_qs = Recording.objects.filter(
        uploader=user,
        deleted_at__isnull=True,
    ).exclude(external_source="")
    imported_count = imported_qs.filter(
        status__in=(
            Recording.STATUS_PUBLISHED,
            Recording.STATUS_PROCESSING,
            Recording.STATUS_PENDING_MOD,
        )
    ).count()
    imported_processing_count = imported_qs.filter(
        status=Recording.STATUS_PROCESSING
    ).count()

    owned_sample_sets_count = user.owned_sample_sets.filter(deleted_at__isnull=True).count()
    server_url = request.build_absolute_uri("/").rstrip("/")
    cfg = SiteConfig.get_solo()

    ttl_choices = [
        (6, _("6 hours")),
        (24, _("24 hours (Recommended)")),
        (72, _("72 hours")),
    ]

    return render(
        request,
        "importer/dashboard.html",
        {
            "new_token": new_token,
            "new_token_name": new_token_name,
            "new_token_expires": new_token_expires,
            "tokens": tokens,
            "imported_count": imported_count,
            "imported_processing_count": imported_processing_count,
            "owned_sample_sets_count": owned_sample_sets_count,
            "remaining_quota_bytes": user.remaining_quota_bytes,
            "storage_quota_bytes": user.storage_quota_bytes,
            "max_upload_mb": cfg.max_upload_mb,
            "server_url": server_url,
            "ttl_choices": ttl_choices,
        },
    )


@login_required
@require_POST
def token_create(request: HttpRequest) -> HttpResponse:
    """Generate a new Personal Import Token and flash it once via session."""
    user = request.user
    if getattr(user, "is_banned", False) or getattr(user, "deleted_at", None) is not None:
        raise PermissionDenied(_("Your account cannot create import tokens."))

    if not check_rate_limit("importer:token_create", str(user.pk), limit=10, window_seconds=3600):
        messages.error(
            request,
            _("You have created too many import tokens recently. Please wait before creating another."),
        )
        return redirect("importer:dashboard")

    active_count = ImportToken.objects.filter(
        user=user,
        revoked_at__isnull=True,
        expires_at__gt=timezone.now(),
    ).count()
    if active_count >= MAX_ACTIVE_TOKENS_PER_USER:
        messages.error(
            request,
            _("You already have %(max)d active import tokens. Please revoke an unused token first.")
            % {"max": MAX_ACTIVE_TOKENS_PER_USER},
        )
        return redirect("importer:dashboard")

    name = (request.POST.get("name") or "").strip()[:120] or "Contrebombarde Migration"
    try:
        ttl_hours = int(request.POST.get("ttl_hours") or 24)
    except (ValueError, TypeError):
        ttl_hours = 24
    if ttl_hours not in ALLOWED_TTL_HOURS:
        ttl_hours = 24

    token_obj, raw_token = ImportToken.create_token(
        user=user,
        name=name,
        ttl_hours=ttl_hours,
    )

    request.session[SESSION_NEW_TOKEN_KEY] = raw_token
    request.session[SESSION_NEW_TOKEN_NAME_KEY] = token_obj.name
    request.session[SESSION_NEW_TOKEN_EXPIRES_KEY] = token_obj.expires_at.isoformat()

    AuditLog.record(
        actor=user,
        action="importer.token_created",
        target_type="import_token",
        target_id=str(token_obj.id),
        summary=f"Created Personal Import Token '{token_obj.name}' ({token_obj.token_prefix}…, TTL {ttl_hours}h).",
        metadata={
            "token_prefix": token_obj.token_prefix,
            "ttl_hours": ttl_hours,
        },
        request=request,
    )

    messages.success(
        request,
        _("Personal Import Token created. Copy it now — for security it will not be shown again."),
    )
    return redirect("importer:dashboard")


@login_required
@require_POST
def token_revoke(request: HttpRequest, pk) -> HttpResponse:
    """Immediately revoke an existing Personal Import Token owned by the current user."""
    token = get_object_or_404(ImportToken, pk=pk, user=request.user)
    if token.revoked_at is None:
        token.revoked_at = timezone.now()
        token.save(update_fields=["revoked_at"])

        AuditLog.record(
            actor=request.user,
            action="importer.token_revoked",
            target_type="import_token",
            target_id=str(token.id),
            summary=f"Revoked Personal Import Token '{token.name}' ({token.token_prefix}…).",
            metadata={"token_prefix": token.token_prefix},
            request=request,
        )
        messages.info(
            request,
            _("Import token '%(name)s' has been revoked.") % {"name": token.name},
        )
    else:
        messages.info(
            request,
            _("Import token '%(name)s' was already revoked.") % {"name": token.name},
        )
    return redirect("importer:dashboard")
