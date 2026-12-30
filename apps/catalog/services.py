"""Domain services for catalog curation, permissions, and sample-set deduplication."""
from __future__ import annotations

import logging
import uuid
from collections import Counter
from typing import Any

from django.apps import apps
from django.db import OperationalError, ProgrammingError, models, transaction
from django.urls import NoReverseMatch
from django.utils import timezone

from apps.catalog.models import (
    Composer,
    LiturgicalSeason,
    PeriodGenre,
    SampleSet,
    SampleSetPhoto,
)
from apps.core.models import AuditLog

logger = logging.getLogger(__name__)


def _get_model_safe(app_label: str, model_name: str):
    """Lazily resolve a model from another app without circular imports."""
    try:
        return apps.get_model(app_label, model_name)
    except LookupError:
        return None


def _model_field_names(model) -> set[str]:
    return {f.name for f in model._meta.get_fields() if hasattr(f, "name")}


def user_is_curator(user) -> bool:
    """Return True if the user holds Curator, Moderator, Staff, or Admin privileges."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    if getattr(user, "is_curator", False) or getattr(user, "is_moderator", False):
        return True
    role = getattr(user, "role", "")
    return role in ("curator", "moderator", "admin")


def user_can_create_sample_set(user) -> bool:
    """Return True if the user may create/manage Sample Sets (Sample Producer or Curator+)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if user_is_curator(user):
        return True
    if getattr(user, "is_sample_producer", False):
        return True
    return getattr(user, "role", "") == "sample_producer"


def user_can_edit_sample_set(user, sample_set: SampleSet) -> bool:
    """Return True if the user may edit or upload photos to the given sample set.

    - Curators, Moderators, Admins, Staff, and Superusers can edit any sample set.
    - Sample Producers can edit ONLY sample sets they created or maintain.
    - Regular users cannot edit sample sets even if they created them.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if sample_set is None:
        return False
    if user_is_curator(user):
        return True
    is_producer = bool(
        getattr(user, "is_sample_producer", False)
        or getattr(user, "role", "") == "sample_producer"
    )
    if not is_producer:
        return False
    if sample_set.created_by_id == user.pk:
        return True
    if sample_set.pk is not None and sample_set.maintainers.filter(pk=user.pk).exists():
        return True
    return False


def _move_recording_links(source: SampleSet, target: SampleSet) -> int:
    """Re-point all Recording M2M and FK links from ``source`` to ``target``."""
    Recording = _get_model_safe("recordings", "Recording")
    if Recording is None:
        return 0

    moved_recording_ids: set[Any] = set()
    try:
        for field in Recording._meta.get_fields():
            related = getattr(field, "related_model", None)
            if related is not SampleSet:
                continue

            if isinstance(field, models.ManyToManyField):
                qs = Recording.objects.filter(**{field.name: source})
                for rec in qs.iterator():
                    m2m = getattr(rec, field.name)
                    m2m.add(target)
                    m2m.remove(source)
                    moved_recording_ids.add(rec.pk)
            elif isinstance(field, models.ForeignKey):
                qs = Recording.objects.filter(**{field.name: source})
                ids = list(qs.values_list("pk", flat=True))
                if ids:
                    qs.update(**{field.name: target})
                    moved_recording_ids.update(ids)
    except (OperationalError, ProgrammingError):
        logger.exception("Failed moving recordings from sample set %s to %s", source.pk, target.pk)

    return len(moved_recording_ids)


def _move_reactions(source: SampleSet, target: SampleSet) -> tuple[int, int]:
    """Transfer interactions.Reaction rows from ``source`` to ``target``, deduplicating conflicts."""
    Reaction = _get_model_safe("interactions", "Reaction")
    if Reaction is None:
        # Fallback when interactions app is not installed yet: aggregate counter only.
        if source.reaction_count:
            target.reaction_count = (target.reaction_count or 0) + source.reaction_count
            target.save(update_fields=["reaction_count", "updated_at"])
        return 0, 0

    moved = 0
    deduplicated = 0
    try:
        fields_by_name = {f.name: f for f in Reaction._meta.get_fields() if hasattr(f, "name")}
        target_type_field = "target_type" if "target_type" in fields_by_name else None
        target_id_field = "target_id" if "target_id" in fields_by_name else None
        if not target_type_field or not target_id_field:
            return 0, 0

        id_field_obj = fields_by_name[target_id_field]
        is_uuid_field = isinstance(id_field_obj, models.UUIDField)
        source_tid = source.id if is_uuid_field else str(source.id)
        target_tid = target.id if is_uuid_field else str(target.id)

        user_field = next((c for c in ("user", "author", "actor") if c in fields_by_name), None)
        kind_field = next((c for c in ("reaction_type", "reaction", "kind") if c in fields_by_name), None)

        source_qs = Reaction.objects.filter(
            **{target_type_field: "sample_set", target_id_field: source_tid}
        )
        for rx in list(source_qs):
            dup_filter: dict[str, Any] = {
                target_type_field: "sample_set",
                target_id_field: target_tid,
            }
            if user_field:
                dup_filter[f"{user_field}_id"] = getattr(rx, f"{user_field}_id")
            if kind_field:
                dup_filter[kind_field] = getattr(rx, kind_field)

            if Reaction.objects.filter(**dup_filter).exists():
                rx.delete()
                deduplicated += 1
            else:
                setattr(rx, target_id_field, target_tid)
                rx.save(update_fields=[target_id_field])
                moved += 1

        total_target_reactions = Reaction.objects.filter(
            **{target_type_field: "sample_set", target_id_field: target_tid}
        ).count()
        target.reaction_count = total_target_reactions
        target.save(update_fields=["reaction_count", "updated_at"])
    except (OperationalError, ProgrammingError):
        logger.exception("Failed moving reactions from sample set %s to %s", source.pk, target.pk)

    return moved, deduplicated


@transaction.atomic
def merge_sample_sets(
    source: SampleSet,
    target: SampleSet,
    actor,
    request=None,
) -> dict[str, Any]:
    """Curator/Admin deduplication: merge ``source`` into ``target`` and soft-delete ``source``.

    Moves:
      - Recording M2M/FK links
      - SampleSetPhoto rows
      - Owners (deduplicated M2M)
      - Reactions (deduplicated by user & reaction type, updating ``target.reaction_count``)
    Then soft-deletes ``source`` and records an immutable ``AuditLog`` entry.
    """
    if source.pk == target.pk:
        raise ValueError("Cannot merge a sample set into itself.")
    if source.deleted_at is not None:
        raise ValueError("Source sample set is already deleted.")
    if target.deleted_at is not None:
        raise ValueError("Target sample set is deleted and cannot receive merged items.")

    # 1. Move Recording M2M / FK links
    recordings_moved = _move_recording_links(source, target)

    # 2. Move SampleSetPhoto rows, preserving order after target's existing photos
    existing_max_order = (
        target.photos.aggregate(max_order=models.Max("sort_order")).get("max_order")
    )
    next_order = (existing_max_order + 1) if existing_max_order is not None else 0
    source_photos = list(SampleSetPhoto.objects.filter(sample_set=source).order_by("sort_order", "created_at"))
    photos_moved = len(source_photos)
    for photo in source_photos:
        photo.sample_set = target
        photo.sort_order = next_order
        next_order += 1
        photo.save(update_fields=["sample_set", "sort_order"])

    # 3. Merge owners (add missing owners to target, clear source)
    source_owner_ids = list(source.owners.values_list("pk", flat=True))
    existing_target_owner_ids = set(target.owners.values_list("pk", flat=True))
    new_owner_ids = [uid for uid in source_owner_ids if uid not in existing_target_owner_ids]
    if new_owner_ids:
        target.owners.add(*new_owner_ids)
    if source_owner_ids:
        source.owners.clear()

    # 4. Merge reactions and sync target.reaction_count
    reactions_moved, reactions_deduplicated = _move_reactions(source, target)

    # 5. Soft-delete source
    now = timezone.now()
    source.deleted_at = now
    source.reaction_count = 0
    source.save(update_fields=["deleted_at", "reaction_count", "updated_at"])

    summary_data: dict[str, Any] = {
        "source_id": str(source.id),
        "source_slug": source.slug,
        "source_name": source.name,
        "target_id": str(target.id),
        "target_slug": target.slug,
        "target_name": target.name,
        "recordings_moved": recordings_moved,
        "photos_moved": photos_moved,
        "owners_added": len(new_owner_ids),
        "owners_total_from_source": len(source_owner_ids),
        "reactions_moved": reactions_moved,
        "reactions_deduplicated": reactions_deduplicated,
        "merged_at": now.isoformat(),
    }

    # 6. Record immutable AuditLog entry
    AuditLog.record(
        actor=actor,
        action="catalog.sample_set_merged",
        target_type="sample_set",
        target_id=str(target.id),
        summary=(
            f"Merged duplicate sample set '{source.name}' ({source.id}) into "
            f"'{target.name}' ({target.id}): moved {recordings_moved} recording(s), "
            f"{photos_moved} photo(s), {len(new_owner_ids)} new owner(s), "
            f"{reactions_moved} reaction(s) ({reactions_deduplicated} deduplicated)."
        ),
        metadata=summary_data,
        request=request,
    )

    return summary_data


# ---------------------------------------------------------------------------
# Free-Text Metadata Curation (Composers, Periods/Genres, Seasons, Tags)
# ---------------------------------------------------------------------------

FREETEXT_CATEGORIES: dict[str, dict[str, Any]] = {
    "composer": {
        "model": Composer,
        "fk_field": "composer",
        "freetext_field": "composer_freetext",
        "max_length": 200,
    },
    "period_genre": {
        "model": PeriodGenre,
        "fk_field": "period_genre",
        "freetext_field": "period_genre_freetext",
        "max_length": 120,
    },
    "liturgical_season": {
        "model": LiturgicalSeason,
        "fk_field": "liturgical_season",
        "freetext_field": "liturgical_season_freetext",
        "max_length": 120,
    },
}

VALID_CURATION_CATEGORIES = ("composer", "period_genre", "liturgical_season", "tags")


def _refresh_recording_search_index(recording) -> None:
    """Refresh the recording search index if the recordings search module is available."""
    try:
        from apps.recordings import search as recordings_search
    except ImportError:
        return

    sync_fn = getattr(recordings_search, "sync_recording_search_index", None)
    if callable(sync_fn):
        try:
            sync_fn(recording)
            return
        except Exception:
            logger.debug("sync_recording_search_index failed for %s", recording.pk, exc_info=True)
            return

    search_cls = getattr(recordings_search, "SearchService", None)
    upsert_fn = getattr(search_cls, "upsert_recording", None) if search_cls else None
    if callable(upsert_fn):
        try:
            upsert_fn(recording)
        except Exception:
            logger.debug("SearchService.upsert_recording failed for %s", recording.pk, exc_info=True)


def _safe_recording_url(recording) -> str:
    if hasattr(recording, "get_absolute_url"):
        try:
            return recording.get_absolute_url()
        except NoReverseMatch:
            return "#"
    return "#"


def _find_canonical_case_insensitive(model_cls, name: str):
    """Find an existing canonical catalog row matching ``name`` case-insensitively (Unicode-safe)."""
    cleaned = " ".join((name or "").strip().split())
    if not cleaned:
        return None
    existing = model_cls.objects.filter(name__iexact=cleaned).first()
    if existing is not None:
        return existing
    target_lower = cleaned.lower()
    for obj in model_cls.objects.all().only("id", "name"):
        if obj.name.strip().lower() == target_lower:
            return obj
    return None


def get_freetext_curation_summary() -> dict[str, list[dict[str, Any]]]:
    """Collect distinct free-text values across active recordings for admin/moderator curation."""
    result: dict[str, list[dict[str, Any]]] = {
        "composer": [],
        "period_genre": [],
        "liturgical_season": [],
        "tags": [],
    }
    Recording = _get_model_safe("recordings", "Recording")
    if Recording is None:
        return result

    try:
        for category, cfg in FREETEXT_CATEGORIES.items():
            model_cls = cfg["model"]
            freetext_field = cfg["freetext_field"]

            canonical_by_key: dict[str, dict[str, str]] = {}
            for obj in model_cls.objects.all().only("id", "name"):
                norm = obj.name.strip().lower()
                if norm and norm not in canonical_by_key:
                    canonical_by_key[norm] = {"id": str(obj.id), "name": obj.name}

            groups: dict[str, dict[str, Any]] = {}
            qs = (
                Recording.objects.filter(deleted_at__isnull=True)
                .exclude(**{freetext_field: ""})
                .only("id", "title", freetext_field)
                .order_by("-created_at")
            )
            for rec in qs.iterator(chunk_size=250):
                raw_val = getattr(rec, freetext_field, "") or ""
                trimmed = raw_val.strip()
                if not trimmed:
                    continue
                key = trimmed.lower()
                grp = groups.get(key)
                if grp is None:
                    grp = {
                        "variant_counts": Counter(),
                        "recording_count": 0,
                        "sample_recordings": [],
                    }
                    groups[key] = grp
                grp["variant_counts"][trimmed] += 1
                grp["recording_count"] += 1
                if len(grp["sample_recordings"]) < 5:
                    grp["sample_recordings"].append(
                        {
                            "id": str(rec.id),
                            "title": rec.title,
                            "url": _safe_recording_url(rec),
                        }
                    )

            entries: list[dict[str, Any]] = []
            for key, grp in groups.items():
                sorted_variants = sorted(
                    grp["variant_counts"].items(),
                    key=lambda item: (-item[1], item[0]),
                )
                display_value = sorted_variants[0][0]
                entries.append(
                    {
                        "display_value": display_value,
                        "raw_variants": [v for v, _ in sorted_variants],
                        "recording_count": grp["recording_count"],
                        "sample_recordings": grp["sample_recordings"],
                        "suggested_match": canonical_by_key.get(key),
                    }
                )
            entries.sort(key=lambda e: (-e["recording_count"], e["display_value"].lower()))
            result[category] = entries

        # Free-form comma-separated tags
        tag_groups: dict[str, dict[str, Any]] = {}
        tags_qs = (
            Recording.objects.filter(deleted_at__isnull=True)
            .exclude(tags="")
            .only("id", "title", "tags")
            .order_by("-created_at")
        )
        for rec in tags_qs.iterator(chunk_size=250):
            seen_in_rec: set[str] = set()
            for part in (rec.tags or "").split(","):
                trimmed = part.strip()
                if not trimmed:
                    continue
                key = trimmed.lower()
                if key in seen_in_rec:
                    continue
                seen_in_rec.add(key)

                grp = tag_groups.get(key)
                if grp is None:
                    grp = {
                        "variant_counts": Counter(),
                        "recording_count": 0,
                        "sample_recordings": [],
                    }
                    tag_groups[key] = grp
                grp["variant_counts"][trimmed] += 1
                grp["recording_count"] += 1
                if len(grp["sample_recordings"]) < 5:
                    grp["sample_recordings"].append(
                        {
                            "id": str(rec.id),
                            "title": rec.title,
                            "url": _safe_recording_url(rec),
                        }
                    )

        tag_entries: list[dict[str, Any]] = []
        for key, grp in tag_groups.items():
            sorted_variants = sorted(
                grp["variant_counts"].items(),
                key=lambda item: (-item[1], item[0]),
            )
            display_value = sorted_variants[0][0]
            tag_entries.append(
                {
                    "display_value": display_value,
                    "raw_variants": [v for v, _ in sorted_variants],
                    "recording_count": grp["recording_count"],
                    "sample_recordings": grp["sample_recordings"],
                    "suggested_match": None,
                }
            )
        tag_entries.sort(key=lambda e: (-e["recording_count"], e["display_value"].lower()))
        result["tags"] = tag_entries
    except (OperationalError, ProgrammingError):
        logger.exception("Failed building free-text curation summary")

    return result


def _freetext_sql_prefilter(field_name: str, source_clean: str, key: str) -> models.Q:
    """Build a SQL pre-filter for free-text matching before Python Unicode confirmation."""
    q = models.Q(**{f"{field_name}__iexact": source_clean}) | models.Q(
        **{f"{field_name}__icontains": source_clean}
    )
    if key != source_clean:
        q |= models.Q(**{f"{field_name}__icontains": key})
    return q


def _tag_sql_prefilter(source_clean: str, key: str) -> models.Q:
    """Build a SQL pre-filter for comma-separated tag matching before Python confirmation."""
    q = models.Q(tags__icontains=source_clean)
    if key != source_clean:
        q |= models.Q(tags__icontains=key)
    return q


@transaction.atomic
def promote_freetext_entry(
    category: str,
    freetext_value: str,
    *,
    canonical_name: str,
    sort_name: str = "",
    target_taxonomy: str = "period_genre",
    remove_tag: bool = True,
    actor=None,
    request=None,
) -> dict[str, Any]:
    """Promote a free-text value (or tag) into a canonical catalog table and update recordings."""
    if category not in VALID_CURATION_CATEGORIES:
        raise ValueError("Invalid curation category.")

    source_clean = (freetext_value or "").strip()
    key = source_clean.lower()
    if not key:
        raise ValueError("Source free-text value cannot be empty.")

    cleaned_name = " ".join((canonical_name or "").strip().split())
    if not cleaned_name:
        raise ValueError("Canonical name cannot be empty.")

    Recording = _get_model_safe("recordings", "Recording")
    if Recording is None:
        raise ValueError("Recordings model is unavailable.")

    updated_recordings = 0

    if category in FREETEXT_CATEGORIES:
        cfg = FREETEXT_CATEGORIES[category]
        model_cls = cfg["model"]
        fk_field = cfg["fk_field"]
        freetext_field = cfg["freetext_field"]
        max_len = cfg["max_length"]

        if len(cleaned_name) > max_len:
            raise ValueError(f"Canonical name cannot exceed {max_len} characters.")

        canonical_obj = _find_canonical_case_insensitive(model_cls, cleaned_name)
        created = False
        if canonical_obj is None:
            if category == "composer":
                cleaned_sort = " ".join((sort_name or "").strip().split())
                if len(cleaned_sort) > 200:
                    raise ValueError("Sort name cannot exceed 200 characters.")
                resolved_actor = (
                    actor if (actor is not None and getattr(actor, "is_authenticated", False)) else None
                )
                canonical_obj = Composer.objects.create(
                    name=cleaned_name,
                    sort_name=cleaned_sort,
                    created_by=resolved_actor,
                )
            else:
                canonical_obj = model_cls.objects.create(name=cleaned_name)
            created = True

        qs = Recording.objects.filter(
            _freetext_sql_prefilter(freetext_field, source_clean, key),
            deleted_at__isnull=True,
        ).exclude(**{freetext_field: ""})
        for rec in qs.iterator(chunk_size=200):
            raw_val = getattr(rec, freetext_field, "") or ""
            if raw_val.strip().lower() != key:
                continue
            setattr(rec, fk_field, canonical_obj)
            setattr(rec, freetext_field, "")
            rec.save(update_fields=[fk_field, freetext_field])
            _refresh_recording_search_index(rec)
            updated_recordings += 1

        AuditLog.record(
            actor=actor,
            action="catalog.freetext_promoted",
            target_type=category,
            target_id=str(canonical_obj.id),
            summary=(
                f"Promoted {category} free-text '{source_clean}' to canonical "
                f"'{canonical_obj.name}' ({'created' if created else 'existing'}); "
                f"updated {updated_recordings} recording(s)."
            ),
            metadata={
                "category": category,
                "freetext_value": source_clean,
                "canonical_id": str(canonical_obj.id),
                "canonical_name": canonical_obj.name,
                "created": created,
                "updated_recordings": updated_recordings,
            },
            request=request,
        )
        return {
            "canonical_id": str(canonical_obj.id),
            "canonical_name": canonical_obj.name,
            "created": created,
            "updated_recordings": updated_recordings,
        }

    # category == "tags"
    if target_taxonomy not in ("period_genre", "liturgical_season"):
        raise ValueError("Target taxonomy must be 'period_genre' or 'liturgical_season'.")

    cfg = FREETEXT_CATEGORIES[target_taxonomy]
    model_cls = cfg["model"]
    fk_field = cfg["fk_field"]
    max_len = cfg["max_length"]

    if len(cleaned_name) > max_len:
        raise ValueError(f"Canonical name cannot exceed {max_len} characters.")

    canonical_obj = _find_canonical_case_insensitive(model_cls, cleaned_name)
    created = False
    if canonical_obj is None:
        canonical_obj = model_cls.objects.create(name=cleaned_name)
        created = True

    qs = Recording.objects.filter(
        _tag_sql_prefilter(source_clean, key),
        deleted_at__isnull=True,
    ).exclude(tags="")
    for rec in qs.iterator(chunk_size=200):
        tokens = [t.strip() for t in (rec.tags or "").split(",") if t.strip()]
        if not any(t.lower() == key for t in tokens):
            continue

        update_fields: list[str] = []
        if getattr(rec, f"{fk_field}_id", None) is None:
            setattr(rec, fk_field, canonical_obj)
            update_fields.append(fk_field)

        if remove_tag:
            remaining = [t for t in tokens if t.lower() != key]
            new_tags = ", ".join(remaining)
            if new_tags != rec.tags:
                rec.tags = new_tags
                update_fields.append("tags")

        if update_fields:
            rec.save(update_fields=update_fields)
            _refresh_recording_search_index(rec)
            updated_recordings += 1

    AuditLog.record(
        actor=actor,
        action="catalog.freetext_promoted",
        target_type=target_taxonomy,
        target_id=str(canonical_obj.id),
        summary=(
            f"Promoted tag '{source_clean}' to {target_taxonomy} "
            f"'{canonical_obj.name}' ({'created' if created else 'existing'}); "
            f"updated {updated_recordings} recording(s)."
        ),
        metadata={
            "category": "tags",
            "source_tag": source_clean,
            "target_taxonomy": target_taxonomy,
            "remove_tag": bool(remove_tag),
            "canonical_id": str(canonical_obj.id),
            "canonical_name": canonical_obj.name,
            "created": created,
            "updated_recordings": updated_recordings,
        },
        request=request,
    )
    return {
        "canonical_id": str(canonical_obj.id),
        "canonical_name": canonical_obj.name,
        "created": created,
        "updated_recordings": updated_recordings,
    }


@transaction.atomic
def merge_freetext_entry(
    category: str,
    freetext_value: str,
    *,
    target_id: str = "",
    target_tag: str = "",
    actor=None,
    request=None,
) -> dict[str, Any]:
    """Merge a free-text value into an existing canonical entry, or rename/merge a tag."""
    if category not in VALID_CURATION_CATEGORIES:
        raise ValueError("Invalid curation category.")

    source_clean = (freetext_value or "").strip()
    key = source_clean.lower()
    if not key:
        raise ValueError("Source free-text value cannot be empty.")

    Recording = _get_model_safe("recordings", "Recording")
    if Recording is None:
        raise ValueError("Recordings model is unavailable.")

    updated_recordings = 0

    if category in FREETEXT_CATEGORIES:
        cfg = FREETEXT_CATEGORIES[category]
        model_cls = cfg["model"]
        fk_field = cfg["fk_field"]
        freetext_field = cfg["freetext_field"]

        try:
            parsed_uuid = uuid.UUID(str(target_id or "").strip())
        except (ValueError, TypeError) as exc:
            raise ValueError("Please select a valid target catalog entry.") from exc

        target_obj = model_cls.objects.filter(pk=parsed_uuid).first()
        if target_obj is None:
            raise ValueError("The selected target catalog entry could not be found.")

        qs = Recording.objects.filter(
            _freetext_sql_prefilter(freetext_field, source_clean, key),
            deleted_at__isnull=True,
        ).exclude(**{freetext_field: ""})
        for rec in qs.iterator(chunk_size=200):
            raw_val = getattr(rec, freetext_field, "") or ""
            if raw_val.strip().lower() != key:
                continue
            setattr(rec, fk_field, target_obj)
            setattr(rec, freetext_field, "")
            rec.save(update_fields=[fk_field, freetext_field])
            _refresh_recording_search_index(rec)
            updated_recordings += 1

        AuditLog.record(
            actor=actor,
            action="catalog.freetext_merged",
            target_type=category,
            target_id=str(target_obj.id),
            summary=(
                f"Merged {category} free-text '{source_clean}' into canonical "
                f"'{target_obj.name}'; updated {updated_recordings} recording(s)."
            ),
            metadata={
                "category": category,
                "freetext_value": source_clean,
                "target_id": str(target_obj.id),
                "target_name": target_obj.name,
                "updated_recordings": updated_recordings,
            },
            request=request,
        )
        return {
            "target_id": str(target_obj.id),
            "target_name": target_obj.name,
            "updated_recordings": updated_recordings,
        }

    # category == "tags"
    new_tag = " ".join((target_tag or "").strip().split())
    if not new_tag:
        raise ValueError("Target tag cannot be empty.")
    if "," in new_tag:
        raise ValueError("Target tag must be a single tag without commas.")

    qs = Recording.objects.filter(
        _tag_sql_prefilter(source_clean, key),
        deleted_at__isnull=True,
    ).exclude(tags="")
    for rec in qs.iterator(chunk_size=200):
        tokens = [t.strip() for t in (rec.tags or "").split(",") if t.strip()]
        if not any(t.lower() == key for t in tokens):
            continue

        new_tokens: list[str] = []
        seen_lower: set[str] = set()
        for tok in tokens:
            replacement = new_tag if tok.lower() == key else tok
            rep_lower = replacement.lower()
            if rep_lower not in seen_lower:
                seen_lower.add(rep_lower)
                new_tokens.append(replacement)

        new_tags_str = ", ".join(new_tokens)
        if len(new_tags_str) > 300:
            new_tags_str = new_tags_str[:300].rstrip(", ")

        if new_tags_str != rec.tags:
            rec.tags = new_tags_str
            rec.save(update_fields=["tags"])
            _refresh_recording_search_index(rec)
            updated_recordings += 1

    AuditLog.record(
        actor=actor,
        action="catalog.tag_merged",
        target_type="recording_tag",
        target_id=new_tag[:128],
        summary=(
            f"Merged tag '{source_clean}' into '{new_tag}'; "
            f"updated {updated_recordings} recording(s)."
        ),
        metadata={
            "category": "tags",
            "source_tag": source_clean,
            "target_tag": new_tag,
            "updated_recordings": updated_recordings,
        },
        request=request,
    )
    return {
        "target_tag": new_tag,
        "updated_recordings": updated_recordings,
    }
