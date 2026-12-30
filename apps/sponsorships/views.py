"""Public support page and webhook receiver views for non-profit sponsorships."""
from __future__ import annotations

from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.core.antispam import check_rate_limit, get_client_ip
from apps.sponsorships.models import (
    SponsorshipProviderConfig,
    SupporterTier,
    UserSponsorship,
)
from apps.sponsorships.services import (
    get_grace_period_days,
    get_highest_active_sponsorship,
    process_webhook_event,
)


@require_GET
def support_page(request):
    """Render the public non-profit support page with tiers, providers, and personal perks."""
    tiers = list(
        SupporterTier.objects.filter(is_active=True).order_by(
            "sort_order", "min_monthly_cents", "name"
        )
    )
    providers = list(
        SponsorshipProviderConfig.objects.filter(is_enabled=True).order_by(
            "sort_order", "display_name"
        )
    )

    context = {
        "tiers": tiers,
        "providers": providers,
        "grace_period_days": get_grace_period_days(),
        "active_tier": None,
        "active_sponsorship": None,
        "user_sponsorships": [],
        "base_quota_bytes": 0,
        "bonus_quota_bytes": 0,
        "total_quota_bytes": 0,
    }

    if request.user.is_authenticated:
        active_sponsorship = get_highest_active_sponsorship(request.user)
        active_tier = active_sponsorship.tier if active_sponsorship is not None else None
        bonus_quota_bytes = max(0, int(request.user.supporter_bonus_quota_bytes or 0))
        total_quota_bytes = max(0, int(request.user.storage_quota_bytes or 0))
        base_quota_bytes = max(0, total_quota_bytes - bonus_quota_bytes)

        context.update(
            {
                "active_tier": active_tier,
                "active_sponsorship": active_sponsorship,
                "user_sponsorships": list(
                    UserSponsorship.objects.select_related("tier")
                    .filter(user=request.user)
                    .order_by("-started_at")[:10]
                ),
                "base_quota_bytes": base_quota_bytes,
                "bonus_quota_bytes": bonus_quota_bytes,
                "total_quota_bytes": total_quota_bytes,
            }
        )

    return render(request, "sponsorships/support.html", context)


MAX_WEBHOOK_BODY_BYTES = 256 * 1024


@csrf_exempt
@require_POST
def webhook_endpoint(request, provider: str):
    """Receive and verify provider-agnostic sponsorship webhooks (IP rate-limited)."""
    client_ip = get_client_ip(request) or "unknown"
    if not check_rate_limit("sponsorships:webhook", client_ip, limit=120, window_seconds=60):
        return JsonResponse(
            {"ok": False, "error": "Too many webhook requests. Please retry shortly."},
            status=429,
        )

    raw_content_length = request.META.get("CONTENT_LENGTH")
    if raw_content_length:
        try:
            content_length = int(raw_content_length)
        except (ValueError, TypeError):
            return JsonResponse(
                {"ok": False, "error": "Invalid Content-Length header."},
                status=400,
            )
        if content_length < 0:
            return JsonResponse(
                {"ok": False, "error": "Invalid Content-Length header."},
                status=400,
            )
        if content_length > MAX_WEBHOOK_BODY_BYTES:
            return JsonResponse(
                {"ok": False, "error": "Webhook payload exceeds maximum allowed size."},
                status=413,
            )

    if len(request.body) > MAX_WEBHOOK_BODY_BYTES:
        return JsonResponse(
            {"ok": False, "error": "Webhook payload exceeds maximum allowed size."},
            status=413,
        )

    status_code, payload = process_webhook_event(provider, request)
    return JsonResponse(payload, status=status_code)
