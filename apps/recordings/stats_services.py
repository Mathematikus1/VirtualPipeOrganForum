"""Usage statistics, timeline bucketing, and visibility authorization services.

Designed to work identically on SQLite and PostgreSQL by performing date/month
bucketing in Python on timezone-normalized timestamps, guaranteeing continuous
zero-filled chronological axes with no database-specific timezone quirks.
"""
from __future__ import annotations

import json
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone
from typing import Any

from django.contrib.auth import get_user_model
from django.db.models import Count, Q, QuerySet
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.catalog.models import SampleSet
from apps.forum.models import ForumPost
from apps.interactions.models import Reaction, ReactionType
from apps.recordings.models import PlayEvent, Recording

RANGE_CHOICES: list[tuple[str, str]] = [
    ("7d", _("7 Days")),
    ("30d", _("30 Days")),
    ("90d", _("90 Days")),
    ("365d", _("12 Months")),
    ("all", _("All Time")),
]
VALID_RANGES: frozenset[str] = frozenset(key for key, _label in RANGE_CHOICES)
DEFAULT_RANGE = "30d"

_DAILY_RANGE_DAYS: dict[str, int] = {
    "7d": 7,
    "30d": 30,
    "90d": 90,
}

_WHITESPACE_RE = re.compile(r"\s+")
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)


def _is_valid_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _ensure_aware(dt: datetime | None) -> datetime | None:
    """Normalize naive datetimes to UTC; return None if absent or invalid."""
    if dt is None or not isinstance(dt, datetime):
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, dt_timezone.utc)
    return dt


def normalize_range_key(range_key: str | None) -> str:
    """Validate and normalize a requested time-range query parameter."""
    cleaned = (range_key or "").strip().lower()
    if cleaned in VALID_RANGES:
        return cleaned
    return DEFAULT_RANGE


def get_range_label(range_key: str) -> str:
    """Return the translated human-readable label for a range key."""
    key = normalize_range_key(range_key)
    for choice_key, label in RANGE_CHOICES:
        if choice_key == key:
            return str(label)
    return str(_("30 Days"))


def _to_local_dt(dt: datetime) -> datetime:
    """Convert an aware or naive datetime to the active Django timezone."""
    aware = _ensure_aware(dt)
    if aware is None:
        return timezone.localtime(timezone.now())
    return timezone.localtime(aware)


def _start_of_day(day: date) -> datetime:
    """Return a timezone-aware midnight datetime for ``day``."""
    naive = datetime.combine(day, time.min)
    tz = timezone.get_current_timezone()
    try:
        return timezone.make_aware(naive, tz)
    except ValueError:
        return timezone.make_aware(naive, dt_timezone.utc)


def _shift_months(year: int, month: int, delta_months: int) -> tuple[int, int]:
    """Shift (year, month) by ``delta_months`` (positive or negative)."""
    total = (year * 12 + (month - 1)) + delta_months
    new_year, zero_month = divmod(total, 12)
    return new_year, zero_month + 1


def _resolve_range_window(range_key: str, now: datetime) -> tuple[datetime | None, str]:
    """Return ``(start_dt, granularity)`` for a normalized range key.

    ``granularity`` is ``"day"`` for 7d/30d/90d and ``"month"`` for 365d/all.
    """
    local_now = _to_local_dt(now)
    today = local_now.date()

    if range_key in _DAILY_RANGE_DAYS:
        days = _DAILY_RANGE_DAYS[range_key]
        start_day = today - timedelta(days=days - 1)
        return _start_of_day(start_day), "day"

    if range_key == "365d":
        start_year, start_month = _shift_months(today.year, today.month, -11)
        return _start_of_day(date(start_year, start_month, 1)), "month"

    return None, "month"


def _bucket_key(dt: datetime, granularity: str) -> str:
    local_dt = _to_local_dt(dt)
    if granularity == "month":
        return local_dt.strftime("%Y-%m")
    return local_dt.strftime("%Y-%m-%d")


def _build_continuous_buckets(
    range_key: str,
    now: datetime,
    *,
    earliest_dt: datetime | None = None,
) -> list[str]:
    """Generate a continuous, ordered list of date or month bucket keys."""
    local_now = _to_local_dt(now)
    today = local_now.date()

    if range_key in _DAILY_RANGE_DAYS:
        days = _DAILY_RANGE_DAYS[range_key]
        start_day = today - timedelta(days=days - 1)
        return [(start_day + timedelta(days=offset)).strftime("%Y-%m-%d") for offset in range(days)]

    if range_key == "365d":
        start_year, start_month = _shift_months(today.year, today.month, -11)
        buckets: list[str] = []
        y, m = start_year, start_month
        for _ in range(12):
            buckets.append(f"{y:04d}-{m:02d}")
            y, m = _shift_months(y, m, 1)
        return buckets

    # "all": monthly buckets from earliest event through current month, or last 12 months if empty
    end_ym = (today.year, today.month)
    if earliest_dt is None:
        start_ym = _shift_months(today.year, today.month, -11)
    else:
        local_earliest = _to_local_dt(earliest_dt)
        start_ym = (local_earliest.year, local_earliest.month)
        if start_ym > end_ym:
            start_ym = end_ym

    buckets = []
    y, m = start_ym
    # Safety cap at 240 months (20 years) in case of corrupted historical dates
    guard = 0
    while (y, m) <= end_ym and guard < 240:
        buckets.append(f"{y:04d}-{m:02d}")
        y, m = _shift_months(y, m, 1)
        guard += 1
    return buckets


def _clean_snippet(text: str, max_len: int = 110) -> str:
    """Collapse whitespace and truncate a comment excerpt safely for activity history."""
    cleaned = _WHITESPACE_RE.sub(" ", (text or "").strip())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


# =============================================================================
# Visibility & Authorization Helpers
# =============================================================================


def user_can_view_sample_set_stats(user, sample_set: SampleSet) -> bool:
    """Return True if ``user`` is allowed to view usage statistics for ``sample_set``."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "has_stats_visibility", False):
        return True
    if not getattr(user, "is_sample_producer", False):
        return False
    if sample_set.created_by_id == user.pk:
        return True
    return sample_set.maintainers.filter(pk=user.pk).exists()


def get_provider_sample_sets_qs(user) -> QuerySet[SampleSet]:
    """Return the active SampleSet queryset visible on the Sample Sets stats view."""
    base = SampleSet.objects.filter(deleted_at__isnull=True)
    if user is None or not getattr(user, "is_authenticated", False):
        return base.none()
    if getattr(user, "has_stats_visibility", False):
        return base
    if getattr(user, "is_curator", False) or getattr(user, "is_sample_producer", False):
        return base.filter(Q(created_by=user) | Q(maintainers=user)).distinct()
    return base.none()


# =============================================================================
# Music / Recording Statistics & Timeline Aggregation
# =============================================================================


def get_music_stats(
    recordings_qs: QuerySet[Recording],
    *,
    range_key: str = DEFAULT_RANGE,
    title: str = "",
    subtitle: str = "",
) -> dict[str, Any]:
    """Aggregate KPIs, continuous timeline, reaction breakdown, per-recording table, and history."""
    norm_range = normalize_range_key(range_key)
    now = timezone.now()
    start_dt, granularity = _resolve_range_window(norm_range, now)

    recordings = list(recordings_qs.select_related("uploader"))
    rec_by_id = {rec.id: rec for rec in recordings}
    rec_ids = list(rec_by_id.keys())
    rec_id_strs = [str(rid) for rid in rec_ids]
    rec_by_id_str = {str(rid): rec for rid, rec in rec_by_id.items()}

    active_reaction_types = list(
        ReactionType.objects.filter(is_active=True).order_by("sort_order", "code")
    )

    if not rec_ids:
        buckets = _build_continuous_buckets(norm_range, now, earliest_dt=None)
        timeline = [
            {"bucket": b, "plays": 0, "reactions": 0, "comments": 0}
            for b in buckets
        ]
        reaction_breakdown = [
            {
                "code": rt.code,
                "label": rt.label,
                "emoji": rt.emoji,
                "count_in_range": 0,
                "count_all_time": 0,
            }
            for rt in active_reaction_types
        ]
        return {
            "range_key": norm_range,
            "range_label": get_range_label(norm_range),
            "granularity": granularity,
            "title": title,
            "subtitle": subtitle,
            "kpis": {
                "recording_count": 0,
                "plays_in_range": 0,
                "plays_all_time": 0,
                "reactions_in_range": 0,
                "reactions_all_time": 0,
                "comments_in_range": 0,
                "comments_all_time": 0,
            },
            "timeline": timeline,
            "timeline_json": json.dumps(timeline),
            "reaction_breakdown": reaction_breakdown,
            "items": [],
            "recent_history": [],
        }

    # --- Plays ---
    play_base_qs = PlayEvent.objects.filter(recording_id__in=rec_ids)
    plays_all_time_by_rec: dict[Any, int] = {
        row["recording_id"]: row["c"]
        for row in play_base_qs.values("recording_id").annotate(c=Count("id"))
    }

    play_range_qs = (
        play_base_qs.filter(created_at__gte=start_dt)
        if start_dt is not None
        else play_base_qs
    )
    play_rows = list(play_range_qs.values_list("recording_id", "created_at"))

    # --- Reactions ---
    reaction_base_qs = Reaction.objects.filter(
        target_type=Reaction.TARGET_RECORDING,
        target_id__in=rec_id_strs,
    )
    reactions_all_time_by_rec: dict[str, int] = {
        str(row["target_id"]): row["c"]
        for row in reaction_base_qs.values("target_id").annotate(c=Count("id"))
        if _is_valid_uuid(row["target_id"])
    }
    reactions_all_time_by_type: dict[int, int] = {
        row["reaction_type_id"]: row["c"]
        for row in reaction_base_qs.values("reaction_type_id").annotate(c=Count("id"))
    }

    reaction_range_qs = (
        reaction_base_qs.filter(created_at__gte=start_dt)
        if start_dt is not None
        else reaction_base_qs
    )
    reaction_rows = [
        (str(tid), rtid, ts)
        for tid, rtid, ts in reaction_range_qs.values_list("target_id", "reaction_type_id", "created_at")
        if _is_valid_uuid(tid)
    ]

    # --- Comments (ForumPost linked to Recording's ForumTopic) ---
    comment_base_qs = ForumPost.objects.filter(
        topic__recording_id__in=rec_ids,
        topic__deleted_at__isnull=True,
        deleted_at__isnull=True,
        is_pending_mod=False,
    )
    comments_all_time_by_rec: dict[Any, int] = {
        row["topic__recording_id"]: row["c"]
        for row in comment_base_qs.values("topic__recording_id").annotate(c=Count("id"))
    }

    comment_range_qs = (
        comment_base_qs.filter(created_at__gte=start_dt)
        if start_dt is not None
        else comment_base_qs
    )
    comment_rows = list(comment_range_qs.values_list("topic__recording_id", "created_at"))

    # Determine earliest event for "all" range bucketing
    earliest_dt: datetime | None = None
    if norm_range == "all":
        all_timestamps: list[datetime] = []
        for _rid, ts in play_rows:
            aware_ts = _ensure_aware(ts)
            if aware_ts is not None:
                all_timestamps.append(aware_ts)
        for _tid, _rtid, ts in reaction_rows:
            aware_ts = _ensure_aware(ts)
            if aware_ts is not None:
                all_timestamps.append(aware_ts)
        for _rid, ts in comment_rows:
            aware_ts = _ensure_aware(ts)
            if aware_ts is not None:
                all_timestamps.append(aware_ts)
        if all_timestamps:
            earliest_dt = min(all_timestamps)

    buckets = _build_continuous_buckets(norm_range, now, earliest_dt=earliest_dt)
    timeline_map: dict[str, dict[str, Any]] = {
        b: {"bucket": b, "plays": 0, "reactions": 0, "comments": 0}
        for b in buckets
    }

    plays_in_range_by_rec: dict[Any, int] = defaultdict(int)
    for rid, ts in play_rows:
        plays_in_range_by_rec[rid] += 1
        aware_ts = _ensure_aware(ts)
        if aware_ts is not None:
            key = _bucket_key(aware_ts, granularity)
            if key in timeline_map:
                timeline_map[key]["plays"] += 1

    reactions_in_range_by_rec: dict[str, int] = defaultdict(int)
    reactions_in_range_by_type: dict[int, int] = defaultdict(int)
    for tid, rtid, ts in reaction_rows:
        reactions_in_range_by_rec[tid] += 1
        reactions_in_range_by_type[rtid] += 1
        aware_ts = _ensure_aware(ts)
        if aware_ts is not None:
            key = _bucket_key(aware_ts, granularity)
            if key in timeline_map:
                timeline_map[key]["reactions"] += 1

    comments_in_range_by_rec: dict[Any, int] = defaultdict(int)
    for rid, ts in comment_rows:
        comments_in_range_by_rec[rid] += 1
        aware_ts = _ensure_aware(ts)
        if aware_ts is not None:
            key = _bucket_key(aware_ts, granularity)
            if key in timeline_map:
                timeline_map[key]["comments"] += 1

    timeline = [timeline_map[b] for b in buckets]

    # Reaction breakdown across active ReactionTypes
    reaction_breakdown = [
        {
            "code": rt.code,
            "label": rt.label,
            "emoji": rt.emoji,
            "count_in_range": reactions_in_range_by_type.get(rt.pk, 0),
            "count_all_time": reactions_all_time_by_type.get(rt.pk, 0),
        }
        for rt in active_reaction_types
    ]

    # Per-recording table items
    items: list[dict[str, Any]] = []
    for rec in recordings:
        rid_str = str(rec.id)
        p_in = plays_in_range_by_rec.get(rec.id, 0)
        p_all = max(int(rec.play_count or 0), plays_all_time_by_rec.get(rec.id, 0), p_in)
        r_in = reactions_in_range_by_rec.get(rid_str, 0)
        r_all = max(int(rec.reaction_count or 0), reactions_all_time_by_rec.get(rid_str, 0), r_in)
        c_in = comments_in_range_by_rec.get(rec.id, 0)
        c_all = max(int(rec.comment_count or 0), comments_all_time_by_rec.get(rec.id, 0), c_in)

        items.append(
            {
                "id": rid_str,
                "title": rec.title,
                "url": rec.get_absolute_url(),
                "stats_url": reverse("recordings:stats_recording_detail", kwargs={"pk": rec.pk}),
                "status": rec.status,
                "status_display": rec.get_status_display(),
                "published_at": rec.published_at,
                "plays_in_range": p_in,
                "plays_all_time": p_all,
                "reactions_in_range": r_in,
                "reactions_all_time": r_all,
                "comments_in_range": c_in,
                "comments_all_time": c_all,
                "uploader_username": rec.uploader.username if rec.uploader_id else "",
            }
        )

    items.sort(
        key=lambda row: (-row["plays_in_range"], -row["plays_all_time"], row["title"].lower())
    )

    kpis = {
        "recording_count": len(recordings),
        "plays_in_range": len(play_rows),
        "plays_all_time": sum(item["plays_all_time"] for item in items),
        "reactions_in_range": len(reaction_rows),
        "reactions_all_time": sum(item["reactions_all_time"] for item in items),
        "comments_in_range": len(comment_rows),
        "comments_all_time": sum(item["comments_all_time"] for item in items),
    }

    # Recent chronological activity (up to 40 events; NEVER expose ip_hash or session_key)
    recent_events: list[dict[str, Any]] = []

    for ev in play_range_qs.order_by("-created_at")[:40]:
        rec = rec_by_id.get(ev.recording_id)
        ev_ts = _ensure_aware(ev.created_at)
        if rec is None or ev_ts is None:
            continue
        listener_detail = (
            str(_("Registered listener")) if ev.user_id else str(_("Guest listener"))
        )
        recent_events.append(
            {
                "timestamp": ev_ts,
                "kind": "play",
                "label": str(_("Play")),
                "recording_title": rec.title,
                "recording_url": rec.get_absolute_url(),
                "item_title": rec.title,
                "item_url": rec.get_absolute_url(),
                "detail": listener_detail,
            }
        )

    for rx in reaction_range_qs.select_related("reaction_type", "user").order_by("-created_at")[:40]:
        if not _is_valid_uuid(rx.target_id):
            continue
        rec = rec_by_id_str.get(str(rx.target_id))
        rx_ts = _ensure_aware(rx.created_at)
        if rec is None or rx_ts is None:
            continue
        actor_name = (
            rx.user.username
            if rx.user_id and getattr(rx.user, "deleted_at", None) is None
            else str(_("Member"))
        )
        recent_events.append(
            {
                "timestamp": rx_ts,
                "kind": "reaction",
                "label": str(_("Reaction")),
                "recording_title": rec.title,
                "recording_url": rec.get_absolute_url(),
                "item_title": rec.title,
                "item_url": rec.get_absolute_url(),
                "detail": f"{rx.reaction_type.emoji} {rx.reaction_type.label} · @{actor_name}",
            }
        )

    for post in (
        comment_range_qs.select_related("author", "topic").order_by("-created_at")[:40]
    ):
        rec = rec_by_id.get(post.topic.recording_id)
        post_ts = _ensure_aware(post.created_at)
        if rec is None or post_ts is None:
            continue
        snippet = _clean_snippet(post.body_markdown)
        detail = f"@{post.display_author}: {snippet}" if snippet else f"@{post.display_author}"
        recent_events.append(
            {
                "timestamp": post_ts,
                "kind": "comment",
                "label": str(_("Comment")),
                "recording_title": rec.title,
                "recording_url": rec.get_absolute_url(),
                "item_title": rec.title,
                "item_url": post.get_absolute_url(),
                "detail": detail,
            }
        )

    recent_events.sort(key=lambda e: _ensure_aware(e["timestamp"]) or _EPOCH_UTC, reverse=True)
    recent_history = recent_events[:40]

    return {
        "range_key": norm_range,
        "range_label": get_range_label(norm_range),
        "granularity": granularity,
        "title": title,
        "subtitle": subtitle,
        "kpis": kpis,
        "timeline": timeline,
        "timeline_json": json.dumps(timeline),
        "reaction_breakdown": reaction_breakdown,
        "items": items,
        "recent_history": recent_history,
    }


# =============================================================================
# Sample Set Statistics & Timeline Aggregation
# =============================================================================


def get_sample_set_stats(
    sample_sets_qs: QuerySet[SampleSet],
    *,
    range_key: str = DEFAULT_RANGE,
) -> dict[str, Any]:
    """Aggregate usage KPIs, timeline, reactions, per-sample-set table, and history."""
    norm_range = normalize_range_key(range_key)
    now = timezone.now()
    start_dt, granularity = _resolve_range_window(norm_range, now)

    sample_sets = list(
        sample_sets_qs.annotate(
            active_owner_count=Count(
                "owners",
                filter=Q(owners__deleted_at__isnull=True),
                distinct=True,
            )
        )
    )
    ss_by_id = {ss.id: ss for ss in sample_sets}
    ss_ids = list(ss_by_id.keys())
    ss_id_strs = [str(sid) for sid in ss_ids]
    ss_by_id_str = {str(sid): ss for sid, ss in ss_by_id.items()}

    active_reaction_types = list(
        ReactionType.objects.filter(is_active=True).order_by("sort_order", "code")
    )

    if not ss_ids:
        buckets = _build_continuous_buckets(norm_range, now, earliest_dt=None)
        timeline = [
            {"bucket": b, "plays": 0, "new_recordings": 0, "reactions": 0}
            for b in buckets
        ]
        reaction_breakdown = [
            {
                "code": rt.code,
                "label": rt.label,
                "emoji": rt.emoji,
                "count_in_range": 0,
                "count_all_time": 0,
            }
            for rt in active_reaction_types
        ]
        return {
            "range_key": norm_range,
            "range_label": get_range_label(norm_range),
            "granularity": granularity,
            "kpis": {
                "sample_set_count": 0,
                "linked_recordings_all_time": 0,
                "linked_recordings_in_range": 0,
                "plays_in_range": 0,
                "plays_all_time": 0,
                "sample_set_reactions_in_range": 0,
                "recording_reactions_in_range": 0,
                "total_owners": 0,
            },
            "timeline": timeline,
            "timeline_json": json.dumps(timeline),
            "reaction_breakdown": reaction_breakdown,
            "items": [],
            "recent_history": [],
        }

    # Distinct active owners across the selected sample sets
    total_owners = (
        SampleSet.owners.through.objects.filter(
            sampleset_id__in=ss_ids,
            user__deleted_at__isnull=True,
        )
        .values("user_id")
        .distinct()
        .count()
    )

    # Map sample sets <-> published active recordings via the M2M through table
    link_rows = list(
        Recording.sample_sets.through.objects.filter(
            sampleset_id__in=ss_ids,
            recording__deleted_at__isnull=True,
            recording__status=Recording.STATUS_PUBLISHED,
        ).values_list("sampleset_id", "recording_id")
    )

    ss_to_rec_ids: dict[Any, set[Any]] = defaultdict(set)
    rec_to_ss_ids: dict[Any, set[Any]] = defaultdict(set)
    for sid, rid in link_rows:
        ss_to_rec_ids[sid].add(rid)
        rec_to_ss_ids[rid].add(sid)

    linked_rec_ids = list(rec_to_ss_ids.keys())
    linked_rec_id_strs = [str(rid) for rid in linked_rec_ids]

    linked_recordings = (
        list(Recording.objects.filter(id__in=linked_rec_ids).select_related("uploader"))
        if linked_rec_ids
        else []
    )
    rec_by_id = {rec.id: rec for rec in linked_recordings}

    # New linked recordings in range
    aware_start_dt = _ensure_aware(start_dt)
    new_recs_in_range: list[tuple[Recording, datetime]] = []
    new_recs_in_range_by_ss: dict[Any, int] = defaultdict(int)
    for rec in linked_recordings:
        event_ts = _ensure_aware(rec.published_at) or _ensure_aware(rec.created_at)
        if event_ts is None:
            continue
        if aware_start_dt is None or event_ts >= aware_start_dt:
            new_recs_in_range.append((rec, event_ts))
            for sid in rec_to_ss_ids.get(rec.id, ()):
                new_recs_in_range_by_ss[sid] += 1

    # Plays on linked recordings
    if linked_rec_ids:
        play_base_qs = PlayEvent.objects.filter(recording_id__in=linked_rec_ids)
        plays_all_time_by_rec: dict[Any, int] = {
            row["recording_id"]: row["c"]
            for row in play_base_qs.values("recording_id").annotate(c=Count("id"))
        }
        play_range_qs = (
            play_base_qs.filter(created_at__gte=start_dt)
            if start_dt is not None
            else play_base_qs
        )
        play_rows = list(play_range_qs.values_list("recording_id", "created_at"))
    else:
        play_range_qs = PlayEvent.objects.none()
        plays_all_time_by_rec = {}
        play_rows = []

    # Reactions on sample sets themselves
    ss_rx_base_qs = Reaction.objects.filter(
        target_type=Reaction.TARGET_SAMPLE_SET,
        target_id__in=ss_id_strs,
    )
    ss_rx_all_time_by_type: dict[int, int] = {
        row["reaction_type_id"]: row["c"]
        for row in ss_rx_base_qs.values("reaction_type_id").annotate(c=Count("id"))
    }
    ss_rx_range_qs = (
        ss_rx_base_qs.filter(created_at__gte=start_dt)
        if start_dt is not None
        else ss_rx_base_qs
    )
    ss_rx_rows = [
        (str(tid), rtid, ts)
        for tid, rtid, ts in ss_rx_range_qs.values_list("target_id", "reaction_type_id", "created_at")
        if _is_valid_uuid(tid)
    ]

    # Reactions on linked recordings
    if linked_rec_id_strs:
        rec_rx_base_qs = Reaction.objects.filter(
            target_type=Reaction.TARGET_RECORDING,
            target_id__in=linked_rec_id_strs,
        )
        rec_rx_range_qs = (
            rec_rx_base_qs.filter(created_at__gte=start_dt)
            if start_dt is not None
            else rec_rx_base_qs
        )
        rec_rx_rows = [
            (str(tid), ts)
            for tid, ts in rec_rx_range_qs.values_list("target_id", "created_at")
            if _is_valid_uuid(tid)
        ]
    else:
        rec_rx_rows = []

    # Earliest timestamp for "all" range bucketing
    earliest_dt: datetime | None = None
    if norm_range == "all":
        all_timestamps: list[datetime] = []
        for _rec, ts in new_recs_in_range:
            aware_ts = _ensure_aware(ts)
            if aware_ts is not None:
                all_timestamps.append(aware_ts)
        for _rid, ts in play_rows:
            aware_ts = _ensure_aware(ts)
            if aware_ts is not None:
                all_timestamps.append(aware_ts)
        for _tid, _rtid, ts in ss_rx_rows:
            aware_ts = _ensure_aware(ts)
            if aware_ts is not None:
                all_timestamps.append(aware_ts)
        for _tid, ts in rec_rx_rows:
            aware_ts = _ensure_aware(ts)
            if aware_ts is not None:
                all_timestamps.append(aware_ts)
        if all_timestamps:
            earliest_dt = min(all_timestamps)

    buckets = _build_continuous_buckets(norm_range, now, earliest_dt=earliest_dt)
    timeline_map: dict[str, dict[str, Any]] = {
        b: {"bucket": b, "plays": 0, "new_recordings": 0, "reactions": 0}
        for b in buckets
    }

    for _rec, ts in new_recs_in_range:
        aware_ts = _ensure_aware(ts)
        if aware_ts is not None:
            key = _bucket_key(aware_ts, granularity)
            if key in timeline_map:
                timeline_map[key]["new_recordings"] += 1

    plays_in_range_by_rec: dict[Any, int] = defaultdict(int)
    for rid, ts in play_rows:
        plays_in_range_by_rec[rid] += 1
        aware_ts = _ensure_aware(ts)
        if aware_ts is not None:
            key = _bucket_key(aware_ts, granularity)
            if key in timeline_map:
                timeline_map[key]["plays"] += 1

    ss_rx_in_range_by_ss: dict[str, int] = defaultdict(int)
    ss_rx_in_range_by_type: dict[int, int] = defaultdict(int)
    for tid, rtid, ts in ss_rx_rows:
        ss_rx_in_range_by_ss[tid] += 1
        ss_rx_in_range_by_type[rtid] += 1
        aware_ts = _ensure_aware(ts)
        if aware_ts is not None:
            key = _bucket_key(aware_ts, granularity)
            if key in timeline_map:
                timeline_map[key]["reactions"] += 1

    for _tid, ts in rec_rx_rows:
        aware_ts = _ensure_aware(ts)
        if aware_ts is not None:
            key = _bucket_key(aware_ts, granularity)
            if key in timeline_map:
                timeline_map[key]["reactions"] += 1

    timeline = [timeline_map[b] for b in buckets]

    reaction_breakdown = [
        {
            "code": rt.code,
            "label": rt.label,
            "emoji": rt.emoji,
            "count_in_range": ss_rx_in_range_by_type.get(rt.pk, 0),
            "count_all_time": ss_rx_all_time_by_type.get(rt.pk, 0),
        }
        for rt in active_reaction_types
    ]

    # Per-recording all-time plays (reconciling denormalized counter + events)
    rec_plays_all_time: dict[Any, int] = {}
    for rec in linked_recordings:
        rec_plays_all_time[rec.id] = max(
            int(rec.play_count or 0),
            plays_all_time_by_rec.get(rec.id, 0),
            plays_in_range_by_rec.get(rec.id, 0),
        )

    # Per-sample-set table
    items: list[dict[str, Any]] = []
    for ss in sample_sets:
        sid_str = str(ss.id)
        ss_rec_ids = ss_to_rec_ids.get(ss.id, set())
        ss_plays_in_range = sum(plays_in_range_by_rec.get(rid, 0) for rid in ss_rec_ids)
        ss_plays_all_time = sum(rec_plays_all_time.get(rid, 0) for rid in ss_rec_ids)
        items.append(
            {
                "id": sid_str,
                "name": ss.name,
                "producer": ss.producer,
                "slug": ss.slug,
                "url": ss.get_absolute_url(),
                "stats_url": reverse("recordings:stats_sample_set_detail", kwargs={"slug": ss.slug}),
                "owner_count": int(getattr(ss, "active_owner_count", 0) or 0),
                "recording_count": len(ss_rec_ids),
                "new_recordings_in_range": new_recs_in_range_by_ss.get(ss.id, 0),
                "plays_in_range": ss_plays_in_range,
                "plays_all_time": ss_plays_all_time,
                "reactions_in_range": ss_rx_in_range_by_ss.get(sid_str, 0),
            }
        )

    items.sort(
        key=lambda row: (-row["plays_in_range"], -row["recording_count"], row["name"].lower())
    )

    kpis = {
        "sample_set_count": len(sample_sets),
        "linked_recordings_all_time": len(linked_rec_ids),
        "linked_recordings_in_range": len(new_recs_in_range),
        "plays_in_range": len(play_rows),
        "plays_all_time": sum(rec_plays_all_time.values()),
        "sample_set_reactions_in_range": len(ss_rx_rows),
        "recording_reactions_in_range": len(rec_rx_rows),
        "total_owners": total_owners,
    }

    # Recent chronological events (new recordings, plays on linked recordings, sample set reactions)
    recent_events: list[dict[str, Any]] = []

    sorted_new_recs = sorted(
        new_recs_in_range,
        key=lambda pair: _ensure_aware(pair[1]) or _EPOCH_UTC,
        reverse=True,
    )[:40]
    for rec, event_ts in sorted_new_recs:
        aware_event_ts = _ensure_aware(event_ts)
        if aware_event_ts is None:
            continue
        ss_names = ", ".join(
            sorted(ss_by_id[sid].name for sid in rec_to_ss_ids.get(rec.id, ()) if sid in ss_by_id)
        )
        uploader_name = rec.uploader.username if rec.uploader_id else ""
        detail_parts = []
        if uploader_name:
            detail_parts.append(f"@{uploader_name}")
        if ss_names:
            detail_parts.append(ss_names)
        recent_events.append(
            {
                "timestamp": aware_event_ts,
                "kind": "recording",
                "label": str(_("New Recording")),
                "recording_title": rec.title,
                "recording_url": rec.get_absolute_url(),
                "item_title": rec.title,
                "item_url": rec.get_absolute_url(),
                "detail": " · ".join(detail_parts),
            }
        )

    if linked_rec_ids:
        for ev in play_range_qs.order_by("-created_at")[:40]:
            rec = rec_by_id.get(ev.recording_id)
            ev_ts = _ensure_aware(ev.created_at)
            if rec is None or ev_ts is None:
                continue
            listener_detail = (
                str(_("Registered listener")) if ev.user_id else str(_("Guest listener"))
            )
            recent_events.append(
                {
                    "timestamp": ev_ts,
                    "kind": "play",
                    "label": str(_("Play")),
                    "recording_title": rec.title,
                    "recording_url": rec.get_absolute_url(),
                    "item_title": rec.title,
                    "item_url": rec.get_absolute_url(),
                    "detail": listener_detail,
                }
            )

    for rx in ss_rx_range_qs.select_related("reaction_type", "user").order_by("-created_at")[:40]:
        if not _is_valid_uuid(rx.target_id):
            continue
        ss = ss_by_id_str.get(str(rx.target_id))
        rx_ts = _ensure_aware(rx.created_at)
        if ss is None or rx_ts is None:
            continue
        actor_name = (
            rx.user.username
            if rx.user_id and getattr(rx.user, "deleted_at", None) is None
            else str(_("Member"))
        )
        recent_events.append(
            {
                "timestamp": rx_ts,
                "kind": "reaction",
                "label": str(_("Sample Set Reaction")),
                "recording_title": ss.name,
                "recording_url": ss.get_absolute_url(),
                "item_title": ss.name,
                "item_url": ss.get_absolute_url(),
                "detail": f"{rx.reaction_type.emoji} {rx.reaction_type.label} · @{actor_name}",
            }
        )

    recent_events.sort(key=lambda e: _ensure_aware(e["timestamp"]) or _EPOCH_UTC, reverse=True)
    recent_history = recent_events[:40]

    return {
        "range_key": norm_range,
        "range_label": get_range_label(norm_range),
        "granularity": granularity,
        "kpis": kpis,
        "timeline": timeline,
        "timeline_json": json.dumps(timeline),
        "reaction_breakdown": reaction_breakdown,
        "items": items,
        "recent_history": recent_history,
    }


# =============================================================================
# Platform-Wide Statistics
# =============================================================================


def get_global_platform_stats(*, range_key: str = DEFAULT_RANGE) -> dict[str, Any]:
    """Aggregate platform-wide music, sample set, and active user statistics."""
    norm_range = normalize_range_key(range_key)
    now = timezone.now()
    start_dt, _granularity = _resolve_range_window(norm_range, now)

    recordings_qs = Recording.objects.filter(
        deleted_at__isnull=True,
        status=Recording.STATUS_PUBLISHED,
    )
    sample_sets_qs = SampleSet.objects.filter(deleted_at__isnull=True)

    music_stats = get_music_stats(
        recordings_qs,
        range_key=norm_range,
        title=str(_("Platform-Wide Concert Hall Statistics")),
        subtitle=str(_("Listening activity, reactions, comments, and catalog usage across the entire platform.")),
    )
    sample_set_stats = get_sample_set_stats(sample_sets_qs, range_key=norm_range)

    User = get_user_model()
    total_users = User.objects.filter(deleted_at__isnull=True, is_active=True).count()

    if start_dt is not None:
        active_uploaders_in_range = (
            recordings_qs.filter(
                Q(published_at__gte=start_dt)
                | Q(published_at__isnull=True, created_at__gte=start_dt)
            )
            .values("uploader_id")
            .distinct()
            .count()
        )
    else:
        active_uploaders_in_range = recordings_qs.values("uploader_id").distinct().count()

    kpis = {
        **music_stats["kpis"],
        "sample_set_count": sample_set_stats["kpis"]["sample_set_count"],
        "linked_recordings_in_range": sample_set_stats["kpis"]["linked_recordings_in_range"],
        "sample_set_reactions_in_range": sample_set_stats["kpis"]["sample_set_reactions_in_range"],
        "total_owners": sample_set_stats["kpis"]["total_owners"],
        "active_uploaders_in_range": active_uploaders_in_range,
        "total_users": total_users,
    }

    return {
        "range_key": norm_range,
        "range_label": get_range_label(norm_range),
        "granularity": music_stats["granularity"],
        "kpis": kpis,
        "music": music_stats,
        "sample_sets": sample_set_stats,
        "timeline": music_stats["timeline"],
        "timeline_json": music_stats["timeline_json"],
        "reaction_breakdown": music_stats["reaction_breakdown"],
        "items": music_stats["items"],
        "sample_set_items": sample_set_stats["items"],
        "recent_history": music_stats["recent_history"],
    }
