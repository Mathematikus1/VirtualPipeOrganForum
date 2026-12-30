"""Views for Music, Sample Set, and Platform-Wide Usage Statistics & Timelines."""
from __future__ import annotations

from typing import Any

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from apps.catalog.models import SampleSet
from apps.recordings.models import Recording
from apps.recordings.stats_services import (
    RANGE_CHOICES,
    get_global_platform_stats,
    get_music_stats,
    get_provider_sample_sets_qs,
    get_sample_set_stats,
    normalize_range_key,
    user_can_view_sample_set_stats,
)


def _music_chart_payload(timeline: list[dict[str, Any]], granularity: str) -> dict[str, Any]:
    return {
        "granularity": granularity,
        "series": [
            {"key": "plays", "label": str(_("Plays")), "color": "#7c2d36"},
            {"key": "reactions", "label": str(_("Reactions / Votes")), "color": "#b4833e"},
            {"key": "comments", "label": str(_("Comments")), "color": "#1f6f50"},
        ],
        "buckets": timeline,
    }


def _sample_set_chart_payload(timeline: list[dict[str, Any]], granularity: str) -> dict[str, Any]:
    return {
        "granularity": granularity,
        "series": [
            {"key": "plays", "label": str(_("Recording Plays")), "color": "#7c2d36"},
            {"key": "reactions", "label": str(_("Reactions / Votes")), "color": "#b4833e"},
            {"key": "new_recordings", "label": str(_("New Recordings")), "color": "#1f6f50"},
        ],
        "buckets": timeline,
    }


def _range_pills(base_url: str, active_range: str, extra_params: dict[str, str] | None = None) -> list[dict[str, Any]]:
    pills: list[dict[str, Any]] = []
    for key, label in RANGE_CHOICES:
        params = [f"range={key}"]
        if extra_params:
            for k, v in extra_params.items():
                if v:
                    params.append(f"{k}={v}")
        pills.append(
            {
                "key": key,
                "label": label,
                "url": f"{base_url}?{'&'.join(params)}",
                "active": key == active_range,
            }
        )
    return pills


@login_required
@require_GET
def stats_overview(request: HttpRequest) -> HttpResponse:
    """Default statistics entry point — displays the authenticated user's music stats."""
    return stats_my_music(request)


@login_required
@require_GET
def stats_my_music(request: HttpRequest) -> HttpResponse:
    """Listening, reaction, and comment statistics for the current user's recordings."""
    range_key = normalize_range_key(request.GET.get("range"))
    recordings_qs = Recording.objects.filter(
        uploader=request.user,
        deleted_at__isnull=True,
    )
    stats = get_music_stats(
        recordings_qs,
        range_key=range_key,
        title=str(_("My Music Statistics")),
        subtitle=str(_("Listening plays, curated reactions, and discussion activity across your uploaded recordings.")),
    )

    base_url = reverse("recordings:stats_my_music")
    context = {
        "active_tab": "my_music",
        "view_mode": "music",
        "page_title": stats["title"],
        "page_subtitle": stats["subtitle"],
        "range_key": range_key,
        "range_label": stats["range_label"],
        "range_pills": _range_pills(base_url, range_key),
        "stats": stats,
        "kpis": stats["kpis"],
        "chart_payload": _music_chart_payload(stats["timeline"], stats["granularity"]),
        "chart_title": str(_("Listening & Engagement Timeline")),
        "reaction_breakdown": stats["reaction_breakdown"],
        "recording_items": stats["items"],
        "sample_set_items": [],
        "recent_history": stats["recent_history"],
        "show_uploader_col": False,
        "breadcrumb_url": "",
        "breadcrumb_label": "",
    }
    return render(request, "recordings/stats_dashboard.html", context)


@login_required
@require_GET
def stats_sample_sets(request: HttpRequest) -> HttpResponse:
    """Usage statistics for sample sets owned/maintained by a producer (or all sets for stats viewers)."""
    user = request.user
    has_global = bool(getattr(user, "has_stats_visibility", False))
    is_producer = bool(getattr(user, "is_sample_producer", False))

    if not (is_producer or has_global):
        raise PermissionDenied(
            _("Sample set usage statistics are available to Sample Owners / Producers and authorized Statistics Viewers.")
        )

    range_key = normalize_range_key(request.GET.get("range"))
    scope = (request.GET.get("scope") or "").strip().lower()

    if has_global and scope == "mine":
        sample_sets_qs = SampleSet.objects.filter(deleted_at__isnull=True).filter(
            Q(created_by=user) | Q(maintainers=user)
        ).distinct()
        subtitle = str(_("Usage metrics for sample sets you created or maintain."))
    else:
        sample_sets_qs = get_provider_sample_sets_qs(user)
        if has_global and (scope == "all" or not scope):
            scope = "all"
            subtitle = str(_("Usage metrics across all active virtual pipe organ sample sets."))
        else:
            scope = "mine"
            subtitle = str(_("Recordings, listening plays, owners, and reactions for your catalog sample sets."))

    stats = get_sample_set_stats(sample_sets_qs, range_key=range_key)
    base_url = reverse("recordings:stats_sample_sets")
    extra_params = {"scope": scope} if has_global else None

    context = {
        "active_tab": "sample_sets",
        "view_mode": "sample_sets",
        "page_title": str(_("Sample Set Usage Statistics")),
        "page_subtitle": subtitle,
        "range_key": range_key,
        "range_label": stats["range_label"],
        "range_pills": _range_pills(base_url, range_key, extra_params=extra_params),
        "scope": scope,
        "can_toggle_scope": has_global,
        "stats": stats,
        "kpis": stats["kpis"],
        "chart_payload": _sample_set_chart_payload(stats["timeline"], stats["granularity"]),
        "chart_title": str(_("Sample Set Activity Timeline")),
        "reaction_breakdown": stats["reaction_breakdown"],
        "recording_items": [],
        "sample_set_items": stats["items"],
        "recent_history": stats["recent_history"],
        "show_uploader_col": False,
        "breadcrumb_url": "",
        "breadcrumb_label": "",
    }
    return render(request, "recordings/stats_dashboard.html", context)


@login_required
@require_GET
def stats_global(request: HttpRequest) -> HttpResponse:
    """Platform-wide usage statistics for Statistics Viewers, Moderators, and Admins."""
    if not getattr(request.user, "has_stats_visibility", False):
        raise PermissionDenied(
            _("Platform-wide usage statistics require Statistics Viewer, Moderator, or Admin access.")
        )

    range_key = normalize_range_key(request.GET.get("range"))
    stats = get_global_platform_stats(range_key=range_key)
    base_url = reverse("recordings:stats_global")

    context = {
        "active_tab": "global",
        "view_mode": "global",
        "page_title": str(_("Platform-Wide Statistics")),
        "page_subtitle": str(
            _("Aggregated listening plays, reactions, discussions, and sample set adoption across the Concert Hall.")
        ),
        "range_key": range_key,
        "range_label": stats["range_label"],
        "range_pills": _range_pills(base_url, range_key),
        "stats": stats,
        "kpis": stats["kpis"],
        "chart_payload": _music_chart_payload(stats["timeline"], stats["granularity"]),
        "chart_title": str(_("Platform Listening & Engagement Timeline")),
        "reaction_breakdown": stats["reaction_breakdown"],
        "recording_items": stats["items"][:50],
        "sample_set_items": stats["sample_set_items"][:50],
        "recent_history": stats["recent_history"],
        "show_uploader_col": True,
        "breadcrumb_url": "",
        "breadcrumb_label": "",
    }
    return render(request, "recordings/stats_dashboard.html", context)


@login_required
@require_GET
def stats_recording_detail(request: HttpRequest, pk) -> HttpResponse:
    """Detailed timeline, reaction breakdown, and activity history for a single recording."""
    has_global = bool(getattr(request.user, "has_stats_visibility", False))
    qs = Recording.objects.select_related("uploader", "composer")
    if not has_global:
        qs = qs.filter(deleted_at__isnull=True)
    recording = get_object_or_404(qs, pk=pk)

    if recording.uploader_id != request.user.pk and not has_global:
        raise PermissionDenied(
            _("You can only view statistics for your own recordings unless you have Statistics Viewer access.")
        )

    range_key = normalize_range_key(request.GET.get("range"))
    stats = get_music_stats(
        Recording.objects.filter(pk=recording.pk),
        range_key=range_key,
        title=recording.title,
        subtitle=(
            _("Performed by %(uploader)s") % {"uploader": recording.uploader.display_name}
            if recording.uploader_id
            else ""
        ),
    )

    base_url = reverse("recordings:stats_recording_detail", kwargs={"pk": recording.pk})
    is_own = recording.uploader_id == request.user.pk

    context = {
        "active_tab": "my_music" if is_own else "global",
        "view_mode": "recording_detail",
        "recording": recording,
        "page_title": recording.title,
        "page_subtitle": stats["subtitle"],
        "range_key": range_key,
        "range_label": stats["range_label"],
        "range_pills": _range_pills(base_url, range_key),
        "stats": stats,
        "kpis": stats["kpis"],
        "chart_payload": _music_chart_payload(stats["timeline"], stats["granularity"]),
        "chart_title": str(_("Recording Activity Timeline")),
        "reaction_breakdown": stats["reaction_breakdown"],
        "recording_items": [],
        "sample_set_items": [],
        "recent_history": stats["recent_history"],
        "show_uploader_col": False,
        "breadcrumb_url": reverse("recordings:stats_my_music")
        if is_own
        else reverse("recordings:stats_global"),
        "breadcrumb_label": str(_("Back to My Music Stats"))
        if is_own
        else str(_("Back to Platform Stats")),
        "target_detail_url": recording.get_absolute_url(),
        "target_detail_label": str(_("Open Recording Page")),
    }
    return render(request, "recordings/stats_dashboard.html", context)


@login_required
@require_GET
def stats_sample_set_detail(request: HttpRequest, slug: str) -> HttpResponse:
    """Detailed usage timeline, linked recordings, and history for a single sample set."""
    sample_set = get_object_or_404(SampleSet, slug=slug, deleted_at__isnull=True)
    if not user_can_view_sample_set_stats(request.user, sample_set):
        raise PermissionDenied(
            _("You are not authorized to view usage statistics for this sample set.")
        )

    range_key = normalize_range_key(request.GET.get("range"))
    stats = get_sample_set_stats(
        SampleSet.objects.filter(pk=sample_set.pk),
        range_key=range_key,
    )

    linked_recordings_qs = Recording.objects.filter(
        sample_sets=sample_set,
        deleted_at__isnull=True,
        status=Recording.STATUS_PUBLISHED,
    )
    linked_music = get_music_stats(linked_recordings_qs, range_key=range_key)

    base_url = reverse("recordings:stats_sample_set_detail", kwargs={"slug": sample_set.slug})
    has_global = bool(getattr(request.user, "has_stats_visibility", False))

    # Only include drilldown links to individual recording stats when the viewer is permitted
    recording_items = []
    for item in linked_music["items"]:
        item_copy = dict(item)
        item_copy["can_view_stats"] = bool(
            has_global or item_copy["uploader_username"] == request.user.username
        )
        recording_items.append(item_copy)

    context = {
        "active_tab": "sample_sets",
        "view_mode": "sample_set_detail",
        "sample_set": sample_set,
        "page_title": sample_set.name,
        "page_subtitle": _("Produced by %(producer)s") % {"producer": sample_set.producer},
        "range_key": range_key,
        "range_label": stats["range_label"],
        "range_pills": _range_pills(base_url, range_key),
        "stats": stats,
        "kpis": stats["kpis"],
        "chart_payload": _sample_set_chart_payload(stats["timeline"], stats["granularity"]),
        "chart_title": str(_("Sample Set Usage Timeline")),
        "reaction_breakdown": stats["reaction_breakdown"],
        "recording_items": recording_items,
        "sample_set_items": [],
        "recent_history": stats["recent_history"],
        "show_uploader_col": True,
        "breadcrumb_url": reverse("recordings:stats_sample_sets"),
        "breadcrumb_label": str(_("Back to Sample Set Stats")),
        "target_detail_url": sample_set.get_absolute_url(),
        "target_detail_label": str(_("Open Sample Set Page")),
    }
    return render(request, "recordings/stats_dashboard.html", context)
