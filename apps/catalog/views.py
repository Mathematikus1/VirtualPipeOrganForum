"""Views for the Sample Set directory, curation/merge tools, and Composer catalog."""
from __future__ import annotations

import json
import logging
import math
import uuid
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError, OperationalError, ProgrammingError, models
from django.db.models import Count, Max, Q
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.urls import NoReverseMatch, reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.catalog.forms import ComposerForm, SampleSetForm, SampleSetMergeForm
from apps.catalog.models import (
    Composer,
    LiturgicalSeason,
    PeriodGenre,
    SampleSet,
    SampleSetPhoto,
    VPOSoftware,
)
from apps.catalog.services import (
    VALID_CURATION_CATEGORIES,
    _get_model_safe,
    _model_field_names,
    get_freetext_curation_summary,
    merge_freetext_entry,
    merge_sample_sets,
    promote_freetext_entry,
    user_can_create_sample_set,
    user_can_edit_sample_set,
    user_is_curator,
)
from apps.core.antispam import check_rate_limit
from apps.core.context_processors import user_is_moderator
from apps.core.models import AuditLog, ModerationItem, SiteConfig

logger = logging.getLogger(__name__)

ALPHABET_LETTERS = [chr(code) for code in range(ord("A"), ord("Z") + 1)]


def _get_site_config_safe() -> SiteConfig:
    try:
        return SiteConfig.get_solo()
    except DatabaseError:
        return SiteConfig()


def _find_sample_set_relation_on_recording(Recording) -> tuple[str | None, bool]:
    """Return ``(field_name, is_m2m)`` for Recording's link to SampleSet."""
    for field in Recording._meta.get_fields():
        if getattr(field, "related_model", None) is SampleSet:
            if isinstance(field, models.ManyToManyField):
                return field.name, True
            if isinstance(field, models.ForeignKey):
                return field.name, False
    return None, False


def _serialize_recording_entry(rec, sample_set: SampleSet) -> dict[str, Any]:
    """Extract safe display & VPOPlayer metadata from a Recording instance."""
    title = getattr(rec, "title", None) or str(rec)

    composer_name = ""
    composer_obj = getattr(rec, "composer", None)
    if composer_obj is not None:
        composer_name = getattr(composer_obj, "name", str(composer_obj))
    elif getattr(rec, "composer_name", ""):
        composer_name = str(getattr(rec, "composer_name"))

    uploader_obj = (
        getattr(rec, "uploader", None)
        or getattr(rec, "user", None)
        or getattr(rec, "author", None)
    )
    uploader_name = ""
    uploader_url = ""
    if uploader_obj is not None:
        uploader_name = getattr(uploader_obj, "display_name", None) or getattr(uploader_obj, "username", "")
        if hasattr(uploader_obj, "get_absolute_url"):
            try:
                uploader_url = uploader_obj.get_absolute_url()
            except NoReverseMatch:
                uploader_url = ""

    detail_url = "#"
    if hasattr(rec, "get_absolute_url"):
        try:
            detail_url = rec.get_absolute_url()
        except NoReverseMatch:
            detail_url = "#"

    stream_url = ""
    fallback_url = ""
    download_url = ""

    # Try direct helper methods/properties on Recording first
    for attr in ("get_stream_url", "stream_url", "opus_url", "audio_url"):
        val = getattr(rec, attr, None)
        if callable(val):
            try:
                val = val()
            except Exception:
                val = None
        if isinstance(val, str) and val:
            stream_url = val
            break

    for attr in ("get_fallback_stream_url", "fallback_stream_url", "aac_url"):
        val = getattr(rec, attr, None)
        if callable(val):
            try:
                val = val()
            except Exception:
                val = None
        if isinstance(val, str) and val:
            fallback_url = val
            break

    # Fall back to inspecting related MediaAsset rows
    if not stream_url and hasattr(rec, "media_assets"):
        try:
            assets = list(
                rec.media_assets.filter(deleted_at__isnull=True, storage_tier="hot")
            )
            by_role = {a.role: a for a in assets}
            opus_asset = by_role.get("stream_opus")
            aac_asset = by_role.get("stream_aac")

            primary = opus_asset or aac_asset
            if primary is not None:
                stream_url = primary.get_playback_url()
            if opus_asset is not None and aac_asset is not None:
                fallback_url = aac_asset.get_playback_url()
            if primary is not None:
                download_url = primary.get_playback_url(
                    download_filename=primary.original_filename or f"{rec.pk}.webm"
                )
        except Exception:
            logger.debug("Could not resolve media_assets for recording %s", rec.pk, exc_info=True)

    duration = (
        getattr(rec, "duration_seconds", None)
        or getattr(rec, "duration_sec", None)
        or getattr(rec, "duration", None)
    )
    raw_lufs = (
        getattr(rec, "integrated_lufs", None)
        if getattr(rec, "integrated_lufs", None) is not None
        else getattr(rec, "lufs", None)
    )
    if (
        isinstance(raw_lufs, (int, float))
        and not isinstance(raw_lufs, bool)
        and math.isfinite(raw_lufs)
    ):
        lufs: float | str = float(raw_lufs)
    else:
        lufs = ""

    raw_peaks = getattr(rec, "safe_waveform_peaks", None)
    if raw_peaks is None:
        raw_peaks = getattr(rec, "waveform_peaks", None) or getattr(rec, "peaks", None)
    safe_peaks: list[float] = []
    if isinstance(raw_peaks, list):
        for p in raw_peaks:
            if isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(p):
                safe_peaks.append(round(max(0.0, min(1.0, float(p))), 4))
    peaks_json = json.dumps(safe_peaks, allow_nan=False) if safe_peaks else ""
    allow_download = bool(getattr(rec, "allow_download", False))
    play_count = getattr(rec, "play_count", 0) or 0
    reaction_count = getattr(rec, "reaction_count", 0) or 0
    created_at = getattr(rec, "published_at", None) or getattr(rec, "created_at", None)

    return {
        "recording": rec,
        "id": str(rec.pk),
        "title": title,
        "composer": composer_name,
        "organ": sample_set.name,
        "uploader_name": uploader_name,
        "uploader_url": uploader_url,
        "detail_url": detail_url,
        "stream_url": stream_url,
        "fallback_url": fallback_url,
        "download_url": download_url or stream_url,
        "allow_download": allow_download,
        "duration": duration,
        "lufs": lufs,
        "peaks_json": peaks_json,
        "play_count": play_count,
        "reaction_count": reaction_count,
        "created_at": created_at,
    }


def _get_published_recordings_for_sample_set(sample_set: SampleSet, limit: int = 30) -> list[dict[str, Any]]:
    """Lazily fetch published recordings linked to ``sample_set``."""
    Recording = _get_model_safe("recordings", "Recording")
    if Recording is None:
        return []

    rel_field, _is_m2m = _find_sample_set_relation_on_recording(Recording)
    if not rel_field:
        return []

    try:
        fields = _model_field_names(Recording)
        filters: dict[str, Any] = {rel_field: sample_set}
        if "deleted_at" in fields:
            filters["deleted_at__isnull"] = True
        if "status" in fields:
            filters["status"] = "published"
        if "is_pending_mod" in fields:
            filters["is_pending_mod"] = False
        if "is_hidden" in fields:
            filters["is_hidden"] = False

        order_by = (
            "-published_at"
            if "published_at" in fields
            else ("-created_at" if "created_at" in fields else "-pk")
        )
        qs = Recording.objects.filter(**filters)
        select_rels = [f for f in ("composer", "uploader", "user", "author") if f in fields]
        if select_rels:
            qs = qs.select_related(*select_rels)
        if "media_assets" in fields:
            qs = qs.prefetch_related("media_assets")

        recs = list(qs.distinct().order_by(order_by)[:limit])
        return [_serialize_recording_entry(rec, sample_set) for rec in recs]
    except (OperationalError, ProgrammingError):
        logger.debug("Could not query recordings for sample set %s", sample_set.pk, exc_info=True)
        return []


def _count_linked_recordings(sample_set: SampleSet) -> int:
    Recording = _get_model_safe("recordings", "Recording")
    if Recording is None:
        return 0
    rel_field, _ = _find_sample_set_relation_on_recording(Recording)
    if not rel_field:
        return 0
    try:
        return Recording.objects.filter(**{rel_field: sample_set}).distinct().count()
    except (OperationalError, ProgrammingError):
        return 0


def _load_embedded_forum_discussion(request: HttpRequest, sample_set: SampleSet) -> dict[str, Any]:
    """Lazily ensure and load the embedded forum discussion thread if apps.forum is available."""
    ctx: dict[str, Any] = {
        "forum_topic": None,
        "topic": None,
        "forum_posts": [],
        "posts": [],
        "post_tree": [],
        "has_forum_thread_partial": False,
    }
    try:
        from apps.forum import services as forum_services
    except ImportError:
        return ctx

    ensure_fn = getattr(forum_services, "ensure_sample_set_topic", None)
    if not callable(ensure_fn):
        return ctx

    try:
        topic = ensure_fn(sample_set)
    except Exception:
        logger.debug("ensure_sample_set_topic failed for %s", sample_set.pk, exc_info=True)
        return ctx

    if topic is None:
        return ctx

    ctx["forum_topic"] = topic
    ctx["topic"] = topic

    posts_data: list[Any] = []
    build_tree_fn = getattr(forum_services, "build_post_tree", None)
    if callable(build_tree_fn) and hasattr(topic, "posts"):
        try:
            posts_qs = topic.posts.select_related("author").order_by("created_at")
            is_mod = bool(
                request.user.is_authenticated
                and (
                    getattr(request.user, "is_moderator", False)
                    or getattr(request.user, "is_staff", False)
                    or getattr(request.user, "is_superuser", False)
                )
            )
            posts_data = build_tree_fn(
                posts_qs,
                include_pending_for_user=(
                    request.user if request.user.is_authenticated else None
                ),
                is_moderator=is_mod,
            )
        except Exception:
            posts_data = []
    elif hasattr(topic, "posts"):
        try:
            qs = topic.posts.all()
            if hasattr(qs.model, "deleted_at"):
                qs = qs.filter(deleted_at__isnull=True)
            posts_data = list(qs)
        except (OperationalError, ProgrammingError):
            posts_data = []

    ctx["forum_posts"] = posts_data
    ctx["posts"] = posts_data
    ctx["post_tree"] = posts_data

    try:
        get_template("forum/partials/nested_thread.html")
        ctx["has_forum_thread_partial"] = True
    except TemplateDoesNotExist:
        ctx["has_forum_thread_partial"] = False

    return ctx


def sample_set_list(request: HttpRequest) -> HttpResponse:
    """Searchable and filterable Virtual Pipe Organ sample-set directory."""
    qs = (
        SampleSet.objects.visible_to(request.user)
        .prefetch_related("compatible_software", "photos")
        .annotate(owner_count=Count("owners", distinct=True))
    )

    q = (request.GET.get("q") or "").strip()
    producer = (request.GET.get("producer") or "").strip()
    acoustics = (request.GET.get("acoustics") or "").strip()
    is_free_param = (request.GET.get("is_free") or "").strip().lower()
    software = (request.GET.get("software") or "").strip()
    sort = (request.GET.get("sort") or "name").strip().lower()

    if q:
        qs = qs.filter(
            Q(name__icontains=q)
            | Q(producer__icontains=q)
            | Q(organ_builder__icontains=q)
            | Q(location__icontains=q)
            | Q(country__icontains=q)
            | Q(description__icontains=q)
        )

    if producer:
        qs = qs.filter(producer__iexact=producer)

    valid_acoustics = {choice[0] for choice in SampleSet.Acoustics.choices}
    if acoustics in valid_acoustics:
        qs = qs.filter(acoustics=acoustics)
    else:
        acoustics = ""

    if is_free_param in ("1", "true", "yes", "free"):
        qs = qs.filter(is_free=True)
        is_free_param = "1"
    elif is_free_param in ("0", "false", "no", "paid"):
        qs = qs.filter(is_free=False)
        is_free_param = "0"
    else:
        is_free_param = ""

    if software:
        qs = qs.filter(compatible_software__slug=software).distinct()

    sort_map = {
        "name": ("name", "producer"),
        "newest": ("-created_at", "name"),
        "most_reacted": ("-reaction_count", "name"),
    }
    if sort not in sort_map:
        sort = "name"
    qs = qs.order_by(*sort_map[sort])

    paginator = Paginator(qs, 18)
    page_obj = paginator.get_page(request.GET.get("page"))

    producers = list(
        SampleSet.objects.visible_to(request.user)
        .exclude(producer="")
        .values_list("producer", flat=True)
        .distinct()
        .order_by("producer")
    )
    software_list = list(VPOSoftware.objects.all())

    query_params = request.GET.copy()
    query_params.pop("page", None)
    filter_querystring = query_params.urlencode()

    return render(
        request,
        "catalog/sample_set_list.html",
        {
            "page_obj": page_obj,
            "sample_sets": page_obj.object_list,
            "total_count": paginator.count,
            "q": q,
            "producer": producer,
            "acoustics": acoustics,
            "is_free": is_free_param,
            "software": software,
            "sort": sort,
            "producers": producers,
            "software_list": software_list,
            "acoustics_choices": SampleSet.Acoustics.choices,
            "filter_querystring": filter_querystring,
            "has_active_filters": any([q, producer, acoustics, is_free_param, software]),
            "can_create_sample_set": user_can_create_sample_set(request.user),
        },
    )


@login_required
def sample_set_create(request: HttpRequest) -> HttpResponse:
    """Allow Sample Owners / Producers and Catalog Curators to add a new Sample Set."""
    if not user_can_create_sample_set(request.user):
        raise PermissionDenied(
            _("Only Sample Owners / Producers and Catalog Curators can add sample sets.")
        )
    form = SampleSetForm(request.POST or None, request.FILES or None)

    if request.method == "POST":
        rate_ok = True
        if not user_is_curator(request.user):
            rate_ok = check_rate_limit(
                "catalog:sample_set_create",
                f"user:{request.user.pk}",
                limit=10,
                window_seconds=3600,
            )

        if not rate_ok:
            form.add_error(
                None,
                _(
                    "You have added several sample sets recently. Please wait a little while before adding another."
                ),
            )
        elif form.is_valid():
            sample_set: SampleSet = form.save(commit=False)
            sample_set.created_by = request.user

            site_config = _get_site_config_safe()
            is_tl0 = getattr(request.user, "trust_level", 0) == 0
            hold_tl0 = bool(
                is_tl0
                and not user_is_curator(request.user)
                and (site_config.hold_tl0_uploads_for_mod or site_config.hold_tl0_posts_for_mod)
            )
            sample_set.is_pending_mod = hold_tl0
            sample_set.save()
            form.save_m2m()

            photo = form.cleaned_data.get("photo")
            if photo is not None:
                SampleSetPhoto.objects.create(
                    sample_set=sample_set,
                    image=photo,
                    caption=(form.cleaned_data.get("photo_caption") or "").strip(),
                    uploaded_by=request.user,
                    sort_order=0,
                )

            if hold_tl0:
                ModerationItem.objects.create(
                    reason=ModerationItem.Reason.TL0_HOLD,
                    status=ModerationItem.Status.PENDING,
                    target_type=ModerationItem.TargetType.SAMPLE_SET,
                    target_id=str(sample_set.id),
                    reported_by=request.user,
                    details=(
                        f"New sample set submitted by TL0 user {request.user.username}: "
                        f"{sample_set.name} ({sample_set.producer})"
                    ),
                )

            AuditLog.record(
                actor=request.user,
                action="catalog.sample_set_created",
                target_type="sample_set",
                target_id=str(sample_set.id),
                summary=f"Created sample set '{sample_set.name}' ({sample_set.producer}).",
                metadata={
                    "slug": sample_set.slug,
                    "producer": sample_set.producer,
                    "is_pending_mod": hold_tl0,
                },
                request=request,
            )

            if hold_tl0:
                messages.info(
                    request,
                    _(
                        '"%(name)s" has been submitted and is pending moderator review before appearing publicly.'
                    )
                    % {"name": sample_set.name},
                )
            else:
                messages.success(
                    request,
                    _('Sample set "%(name)s" has been added to the catalog.')
                    % {"name": sample_set.name},
                )
            return redirect(sample_set.get_absolute_url())

    return render(
        request,
        "catalog/sample_set_form.html",
        {
            "form": form,
            "is_edit": False,
            "sample_set": None,
        },
    )


def sample_set_detail(request: HttpRequest, slug: str) -> HttpResponse:
    """Full sample-set specification sheet, gallery, reactions, ownership, recordings, and discussion."""
    sample_set = get_object_or_404(
        SampleSet.objects.select_related("created_by").prefetch_related(
            "compatible_software", "photos", "owners"
        ),
        slug=slug,
        deleted_at__isnull=True,
    )

    if sample_set.is_pending_mod:
        can_view_pending = request.user.is_authenticated and (
            sample_set.created_by_id == request.user.pk or user_is_curator(request.user)
        )
        if not can_view_pending:
            raise Http404(_("Sample set is pending moderation."))

    is_owner = (
        request.user.is_authenticated
        and sample_set.owners.filter(pk=request.user.pk).exists()
    )
    owners_list = list(sample_set.owners.filter(deleted_at__isnull=True).order_by("username")[:20])
    owner_count = sample_set.owners.filter(deleted_at__isnull=True).count()

    can_edit = user_can_edit_sample_set(request.user, sample_set)
    can_merge = user_is_curator(request.user)

    recording_entries = _get_published_recordings_for_sample_set(sample_set)
    if sample_set.is_pending_mod:
        forum_ctx = {
            "forum_topic": None,
            "topic": None,
            "forum_posts": [],
            "posts": [],
            "post_tree": [],
            "has_forum_thread_partial": False,
        }
    else:
        forum_ctx = _load_embedded_forum_discussion(request, sample_set)

    context = {
        "sample_set": sample_set,
        "photos": list(sample_set.photos.all()),
        "compatible_software": list(sample_set.compatible_software.all()),
        "is_owner": is_owner,
        "owners_list": owners_list,
        "owner_count": owner_count,
        "can_edit": can_edit,
        "can_merge": can_merge,
        "recording_entries": recording_entries,
        **forum_ctx,
    }
    return render(request, "catalog/sample_set_detail.html", context)


@login_required
def sample_set_edit(request: HttpRequest, slug: str) -> HttpResponse:
    """Allow Sample Owners / Producers, Curators, Moderators, or Admins to edit a Sample Set."""
    sample_set = get_object_or_404(
        SampleSet.objects.prefetch_related("photos", "compatible_software"),
        slug=slug,
        deleted_at__isnull=True,
    )
    if not user_can_edit_sample_set(request.user, sample_set):
        raise PermissionDenied(_("You do not have permission to edit this sample set."))

    if request.method == "POST":
        if not check_rate_limit(
            "catalog:sample_set_edit",
            f"user:{request.user.pk}",
            limit=25,
            window_seconds=3600,
        ):
            messages.error(
                request,
                _("You have made too many sample set edits recently. Please wait before trying again."),
            )
            return redirect("catalog:sample_set_edit", slug=sample_set.slug)

    if request.method == "POST" and request.POST.get("delete_photo_id"):
        raw_photo_id = (request.POST.get("delete_photo_id") or "").strip()
        try:
            photo_id = uuid.UUID(raw_photo_id)
        except (ValueError, TypeError):
            messages.error(request, _("Invalid photo identifier."))
            return redirect("catalog:sample_set_edit", slug=sample_set.slug)
        photo = get_object_or_404(SampleSetPhoto, pk=photo_id, sample_set=sample_set)
        photo.delete()
        AuditLog.record(
            actor=request.user,
            action="catalog.sample_set_photo_deleted",
            target_type="sample_set",
            target_id=str(sample_set.id),
            summary=f"Deleted photo {photo_id} from sample set '{sample_set.name}'.",
            metadata={"photo_id": str(photo_id)},
            request=request,
        )
        messages.info(request, _("Photo removed from gallery."))
        return redirect("catalog:sample_set_edit", slug=sample_set.slug)

    form = SampleSetForm(request.POST or None, request.FILES or None, instance=sample_set)

    if request.method == "POST" and form.is_valid():
        photo = form.cleaned_data.get("photo")
        if photo is not None and sample_set.photos.count() >= 15:
            form.add_error(
                "photo",
                _("A sample set can have at most 15 photos. Please remove an existing photo first."),
            )
        else:
            sample_set = form.save()

            if photo is not None:
                max_order = sample_set.photos.aggregate(m=Max("sort_order")).get("m")
                next_order = (max_order + 1) if max_order is not None else 0
                SampleSetPhoto.objects.create(
                    sample_set=sample_set,
                    image=photo,
                    caption=(form.cleaned_data.get("photo_caption") or "").strip(),
                    uploaded_by=request.user,
                    sort_order=next_order,
                )

            AuditLog.record(
                actor=request.user,
                action="catalog.sample_set_updated",
                target_type="sample_set",
                target_id=str(sample_set.id),
                summary=f"Updated sample set '{sample_set.name}' ({sample_set.producer}).",
                metadata={"slug": sample_set.slug},
                request=request,
            )
            messages.success(
                request,
                _('Changes to "%(name)s" have been saved.') % {"name": sample_set.name},
            )
            return redirect(sample_set.get_absolute_url())

    return render(
        request,
        "catalog/sample_set_form.html",
        {
            "form": form,
            "is_edit": True,
            "sample_set": sample_set,
            "existing_photos": list(sample_set.photos.all()),
        },
    )


@login_required
@require_POST
def sample_set_toggle_own(request: HttpRequest, slug: str) -> HttpResponse:
    """Toggle whether the signed-in musician owns this organ sample set."""
    sample_set = get_object_or_404(SampleSet, slug=slug, deleted_at__isnull=True)
    if sample_set.is_pending_mod:
        can_access = (
            sample_set.created_by_id == request.user.pk
            or user_is_curator(request.user)
            or getattr(request.user, "is_moderator", False)
            or getattr(request.user, "is_staff", False)
            or getattr(request.user, "is_superuser", False)
        )
        if not can_access:
            raise Http404(_("Sample set is pending moderation."))

    if sample_set.owners.filter(pk=request.user.pk).exists():
        sample_set.owners.remove(request.user)
        owns = False
        msg = _('Removed "%(name)s" from your owned sample sets.') % {"name": sample_set.name}
    else:
        sample_set.owners.add(request.user)
        owns = True
        msg = _('Marked "%(name)s" as owned on your profile.') % {"name": sample_set.name}

    owner_count = sample_set.owners.filter(deleted_at__isnull=True).count()
    wants_json = (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in (request.headers.get("Accept") or "")
    )
    if wants_json:
        return JsonResponse({"owns": owns, "owner_count": owner_count, "message": msg})

    messages.success(request, msg)
    return redirect(sample_set.get_absolute_url())


@login_required
def sample_set_merge(request: HttpRequest, slug: str) -> HttpResponse:
    """Curator/Admin deduplication workflow merging a duplicate sample set into a target."""
    if not user_is_curator(request.user):
        raise PermissionDenied(_("Only Curators and Administrators can merge duplicate sample sets."))

    source = get_object_or_404(
        SampleSet.objects.prefetch_related("photos", "owners"),
        slug=slug,
        deleted_at__isnull=True,
    )
    form = SampleSetMergeForm(request.POST or None, source=source)

    if request.method == "POST" and form.is_valid():
        target: SampleSet = form.cleaned_data["target"]
        try:
            result = merge_sample_sets(source, target, actor=request.user, request=request)
        except ValueError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(
                request,
                _(
                    'Merged "%(source_name)s" into "%(target_name)s". '
                    "Moved %(recordings_moved)d recording(s), "
                    "%(photos_moved)d photo(s), "
                    "%(owners_added)d new owner(s), and "
                    "%(reactions_moved)d reaction(s)."
                )
                % {
                    "source_name": result["source_name"],
                    "target_name": result["target_name"],
                    "recordings_moved": result["recordings_moved"],
                    "photos_moved": result["photos_moved"],
                    "owners_added": result["owners_added"],
                    "reactions_moved": result["reactions_moved"],
                },
            )
            return redirect(target.get_absolute_url())

    return render(
        request,
        "catalog/sample_set_merge.html",
        {
            "source": source,
            "form": form,
            "source_recordings_count": _count_linked_recordings(source),
            "source_photos_count": source.photos.count(),
            "source_owners_count": source.owners.count(),
            "source_reactions_count": source.reaction_count,
        },
    )


def composer_list(request: HttpRequest) -> HttpResponse:
    """Browse and search composers in the repertoire catalog."""
    qs = Composer.objects.all()

    q = (request.GET.get("q") or "").strip()
    letter = (request.GET.get("letter") or "").strip().upper()
    if len(letter) != 1 or letter not in ALPHABET_LETTERS:
        letter = ""

    if q:
        qs = qs.filter(
            Q(name__icontains=q)
            | Q(sort_name__icontains=q)
            | Q(nationality__icontains=q)
            | Q(bio__icontains=q)
        )
    if letter:
        qs = qs.filter(Q(sort_name__istartswith=letter) | Q(name__istartswith=letter))

    qs = qs.order_by("sort_name", "name")

    paginator = Paginator(qs, 40)
    page_obj = paginator.get_page(request.GET.get("page"))

    query_params = request.GET.copy()
    query_params.pop("page", None)
    filter_querystring = query_params.urlencode()

    return render(
        request,
        "catalog/composer_list.html",
        {
            "page_obj": page_obj,
            "composers": page_obj.object_list,
            "total_count": paginator.count,
            "q": q,
            "letter": letter,
            "alphabet": ALPHABET_LETTERS,
            "filter_querystring": filter_querystring,
        },
    )


@login_required
def composer_create(request: HttpRequest) -> HttpResponse:
    """Add a new composer to the repertoire catalog."""
    form = ComposerForm(request.POST or None)

    if request.method == "POST":
        rate_ok = True
        if not user_is_curator(request.user):
            rate_ok = check_rate_limit(
                "catalog:composer_create",
                f"user:{request.user.pk}",
                limit=15,
                window_seconds=3600,
            )

        if not rate_ok:
            form.add_error(
                None,
                _("Too many composer submissions recently. Please try again in a little while."),
            )
        elif form.is_valid():
            composer: Composer = form.save(commit=False)
            composer.created_by = request.user
            composer.save()

            AuditLog.record(
                actor=request.user,
                action="catalog.composer_created",
                target_type="composer",
                target_id=str(composer.id),
                summary=f"Added composer '{composer.name}'.",
                metadata={"slug": composer.slug, "sort_name": composer.sort_name},
                request=request,
            )

            messages.success(
                request,
                _('Composer "%(name)s" has been added to the catalog.') % {"name": composer.name},
            )
            return redirect("catalog:composer_list")

    return render(
        request,
        "catalog/composer_form.html",
        {
            "form": form,
        },
    )


@login_required
def freetext_curation_view(request: HttpRequest) -> HttpResponse:
    """Moderator/Admin dashboard to promote or merge free-text metadata into canonical tables."""
    if not user_is_moderator(request.user):
        raise PermissionDenied(
            _("Only Moderators and Site Administrators can curate free-text metadata.")
        )

    active_tab = (request.GET.get("tab") or "composer").strip().lower()
    if active_tab not in VALID_CURATION_CATEGORIES:
        active_tab = "composer"

    summary = get_freetext_curation_summary()
    counts = {cat: len(summary.get(cat, [])) for cat in VALID_CURATION_CATEGORIES}
    total_entries = sum(counts.values())

    canonical_choices: list[Any] = []
    if active_tab == "composer":
        canonical_choices = list(Composer.objects.order_by("sort_name", "name").only("id", "name", "sort_name"))
    elif active_tab == "period_genre":
        canonical_choices = list(PeriodGenre.objects.order_by("name").only("id", "name"))
    elif active_tab == "liturgical_season":
        canonical_choices = list(LiturgicalSeason.objects.order_by("name").only("id", "name"))

    existing_tags = [entry["display_value"] for entry in summary.get("tags", [])]

    return render(
        request,
        "catalog/freetext_curation.html",
        {
            "active_tab": active_tab,
            "active_entries": summary.get(active_tab, []),
            "counts": counts,
            "total_entries": total_entries,
            "canonical_choices": canonical_choices,
            "existing_tags": existing_tags,
        },
    )


@login_required
@require_POST
def freetext_promote_view(request: HttpRequest) -> HttpResponse:
    """Promote a free-text metadata value or tag into a canonical catalog model."""
    if not user_is_moderator(request.user):
        raise PermissionDenied(
            _("Only Moderators and Site Administrators can curate free-text metadata.")
        )

    category = (request.POST.get("category") or "").strip().lower()
    redirect_tab = category if category in VALID_CURATION_CATEGORIES else "composer"
    freetext_value = (request.POST.get("freetext_value") or "").strip()
    canonical_name = (request.POST.get("canonical_name") or "").strip()
    sort_name = (request.POST.get("sort_name") or "").strip()
    target_taxonomy = (request.POST.get("target_taxonomy") or "period_genre").strip().lower()
    remove_tag = request.POST.get("remove_tag") in ("1", "true", "on", "yes")

    try:
        result = promote_freetext_entry(
            category,
            freetext_value,
            canonical_name=canonical_name,
            sort_name=sort_name,
            target_taxonomy=target_taxonomy,
            remove_tag=remove_tag,
            actor=request.user,
            request=request,
        )
    except (ValueError, ValidationError) as exc:
        messages.error(request, str(exc))
    else:
        if result["created"]:
            messages.success(
                request,
                _(
                    'Created canonical entry "%(name)s" and updated %(count)d recording(s).'
                )
                % {
                    "name": result["canonical_name"],
                    "count": result["updated_recordings"],
                },
            )
        else:
            messages.success(
                request,
                _(
                    'Linked to existing canonical entry "%(name)s" and updated %(count)d recording(s).'
                )
                % {
                    "name": result["canonical_name"],
                    "count": result["updated_recordings"],
                },
            )

    return redirect(f"{reverse('catalog:freetext_curation')}?tab={redirect_tab}")


@login_required
@require_POST
def freetext_merge_view(request: HttpRequest) -> HttpResponse:
    """Merge a free-text value into an existing canonical entry or rename/merge a tag."""
    if not user_is_moderator(request.user):
        raise PermissionDenied(
            _("Only Moderators and Site Administrators can curate free-text metadata.")
        )

    category = (request.POST.get("category") or "").strip().lower()
    redirect_tab = category if category in VALID_CURATION_CATEGORIES else "composer"
    freetext_value = (request.POST.get("freetext_value") or "").strip()
    target_id = (request.POST.get("target_id") or "").strip()
    target_tag = (request.POST.get("target_tag") or "").strip()

    try:
        result = merge_freetext_entry(
            category,
            freetext_value,
            target_id=target_id,
            target_tag=target_tag,
            actor=request.user,
            request=request,
        )
    except (ValueError, ValidationError) as exc:
        messages.error(request, str(exc))
    else:
        if category == "tags":
            messages.success(
                request,
                _(
                    'Merged tag "%(source)s" into "%(target)s" across %(count)d recording(s).'
                )
                % {
                    "source": freetext_value,
                    "target": result["target_tag"],
                    "count": result["updated_recordings"],
                },
            )
        else:
            messages.success(
                request,
                _(
                    'Merged "%(source)s" into "%(target)s" across %(count)d recording(s).'
                )
                % {
                    "source": freetext_value,
                    "target": result["target_name"],
                    "count": result["updated_recordings"],
                },
            )

    return redirect(f"{reverse('catalog:freetext_curation')}?tab={redirect_tab}")
