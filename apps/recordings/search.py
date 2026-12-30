"""Diacritic-insensitive full-text & faceted search (SQLite FTS5 + PostgreSQL SearchVector)."""
from __future__ import annotations

import logging
import math
import re
import unicodedata
import uuid
from collections.abc import Mapping
from typing import Any

from django.apps import apps
from django.db import DatabaseError, connection
from django.db.models import Case, IntegerField, Q, QuerySet, Value, When

from apps.recordings.models import Recording

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
MAX_SEARCH_PARAM_LEN = 200
_LIGATURE_MAP = str.maketrans(
    {
        "ß": "ss",
        "æ": "ae",
        "œ": "oe",
        "ø": "o",
        "ł": "l",
        "đ": "d",
        "ð": "d",
        "þ": "th",
    }
)


def normalize_text(text: str | None) -> str:
    """Fold Unicode diacritics (NFKD), ligatures, and case for accent-insensitive search."""
    if not text:
        return ""
    lowered = str(text).lower().translate(_LIGATURE_MAP)
    decomposed = unicodedata.normalize("NFKD", lowered)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.split())


_MAX_SAFE_INT = 2_147_483_647


def _is_valid_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _is_uuid(value: str) -> bool:
    return _is_valid_uuid(value)


def _is_truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        f = float(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    try:
        val = int(f)
    except (ValueError, TypeError, OverflowError):
        return None
    return max(0, min(val, _MAX_SAFE_INT))


def _get_field_safe(model, field_name: str):
    if model is None:
        return None
    try:
        return model._meta.get_field(field_name)
    except Exception:  # noqa: BLE001
        return None


def _model_has_field(model, field_name: str) -> bool:
    return _get_field_safe(model, field_name) is not None


def _build_related_filter(prefix: str, target_model, raw_value: str) -> Q:
    """Build a flexible Q filter matching a catalog relation by UUID, int PK, slug, or name."""
    val = (raw_value or "").strip()
    if not val:
        return Q()

    if target_model is not None:
        pk_field = target_model._meta.pk
        pk_type = pk_field.get_internal_type() if pk_field else ""
        if pk_type == "UUIDField" and _is_uuid(val):
            return Q(**{f"{prefix}__pk": val})
        if pk_type in ("AutoField", "BigAutoField", "IntegerField") and val.isdigit():
            return Q(**{f"{prefix}__pk": int(val)})

    q_obj = Q()
    if target_model is not None and _model_has_field(target_model, "slug"):
        q_obj |= Q(**{f"{prefix}__slug__iexact": val})
    if target_model is not None and _model_has_field(target_model, "name"):
        q_obj |= Q(**{f"{prefix}__name__icontains": val})
    elif target_model is not None and _model_has_field(target_model, "title"):
        q_obj |= Q(**{f"{prefix}__title__icontains": val})
    if not q_obj:
        q_obj = Q(**{f"{prefix}__pk": val})
    return q_obj


def build_recording_search_text(recording: Recording) -> str:
    """Assemble diacritic-folded searchable text for a Recording across all related metadata."""
    parts: list[str] = [
        recording.title,
        recording.catalogue_number,
        recording.composer_freetext,
        recording.period_genre_freetext,
        recording.liturgical_season_freetext,
        recording.vpo_software_version,
        recording.get_acoustics_display() if recording.acoustics else "",
        recording.tags,
        recording.registration_notes,
        recording.description,
    ]

    if recording.composer_id and recording.composer is not None:
        parts.append(str(recording.composer))
        for attr in ("name", "full_name", "sort_name", "country", "nationality"):
            val = getattr(recording.composer, attr, "")
            if val:
                parts.append(str(val))

    if recording.period_genre_id and recording.period_genre is not None:
        parts.append(str(recording.period_genre))

    if recording.liturgical_season_id and recording.liturgical_season is not None:
        parts.append(str(recording.liturgical_season))

    if recording.vpo_software_id and recording.vpo_software is not None:
        parts.append(str(recording.vpo_software))

    if recording.uploader_id and recording.uploader is not None:
        parts.append(recording.uploader.username)
        display_name = getattr(recording.uploader, "display_name", "")
        if display_name and display_name != recording.uploader.username:
            parts.append(display_name)

    if recording.pk:
        for ss in recording.sample_sets.all():
            parts.append(str(ss))
            for attr in ("name", "location", "city", "country", "church_name", "organ_name"):
                val = getattr(ss, attr, "")
                if val:
                    parts.append(str(val))
            for rel_attr in ("producer", "organ_builder"):
                rel_val = getattr(ss, rel_attr, None)
                if rel_val is not None:
                    parts.append(str(rel_val))

    return normalize_text(" ".join(p for p in parts if p))


def ensure_fts5_table() -> bool:
    """Lazily create the SQLite FTS5 virtual table ``recordings_fts``."""
    if connection.vendor != "sqlite":
        return False
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS recordings_fts USING fts5(
                    recording_id UNINDEXED,
                    search_text,
                    tokenize='unicode61 remove_diacritics 2'
                );
                """
            )
        return True
    except DatabaseError:
        logger.warning("SQLite FTS5 unavailable; search will use ORM fallback.", exc_info=True)
        return False


def remove_recording_from_search_index(recording_id) -> None:
    """Delete a recording entry from the SQLite FTS5 index."""
    if connection.vendor != "sqlite":
        return
    if not ensure_fts5_table():
        return
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM recordings_fts WHERE recording_id = %s;",
                [str(recording_id)],
            )
    except DatabaseError:
        logger.warning("Failed removing recording %s from FTS5 index", recording_id, exc_info=True)


def sync_recording_search_index(recording: Recording) -> None:
    """Upsert or remove a Recording in the SQLite FTS5 index."""
    if connection.vendor != "sqlite":
        return
    if not ensure_fts5_table():
        return
    rec_id = str(recording.pk)
    try:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM recordings_fts WHERE recording_id = %s;", [rec_id])
            if (
                recording.status == Recording.STATUS_PUBLISHED
                and recording.deleted_at is None
            ):
                search_text = build_recording_search_text(recording)
                cursor.execute(
                    "INSERT INTO recordings_fts (recording_id, search_text) VALUES (%s, %s);",
                    [rec_id, search_text],
                )
    except DatabaseError:
        logger.warning("Failed syncing recording %s to FTS5 index", rec_id, exc_info=True)


def rebuild_fts5_index() -> int:
    """Rebuild the entire SQLite FTS5 ``recordings_fts`` virtual table from published recordings."""
    if connection.vendor != "sqlite":
        return 0
    if not ensure_fts5_table():
        return 0

    qs = (
        Recording.objects.filter(
            status=Recording.STATUS_PUBLISHED,
            deleted_at__isnull=True,
        )
        .select_related(
            "uploader",
            "composer",
            "period_genre",
            "liturgical_season",
            "vpo_software",
        )
        .prefetch_related("sample_sets")
    )

    rows: list[tuple[str, str]] = []
    for rec in qs.iterator(chunk_size=200):
        rows.append((str(rec.pk), build_recording_search_text(rec)))

    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM recordings_fts;")
        if rows:
            cursor.executemany(
                "INSERT INTO recordings_fts (recording_id, search_text) VALUES (%s, %s);",
                rows,
            )
    return len(rows)


class SearchService:
    """Full-text & rich faceted search engine across published recordings."""

    SORT_OPTIONS = [
        ("newest", "Newest First"),
        ("relevance", "Best Match"),
        ("most_played", "Most Played"),
        ("most_reacted", "Most Reacted"),
        ("most_discussed", "Most Discussed"),
        ("duration_asc", "Shortest First"),
        ("duration_desc", "Longest First"),
    ]

    @classmethod
    def base_queryset(cls) -> QuerySet[Recording]:
        return (
            Recording.objects.filter(
                status=Recording.STATUS_PUBLISHED,
                deleted_at__isnull=True,
            )
            .select_related(
                "uploader",
                "composer",
                "period_genre",
                "liturgical_season",
                "vpo_software",
            )
            .prefetch_related("sample_sets", "media_assets")
        )

    @classmethod
    def _fts5_match_ids(cls, raw_query: str) -> list[str] | None:
        """Query SQLite FTS5 and return ranked recording UUID strings, or None if unavailable."""
        if connection.vendor != "sqlite":
            return None
        if not ensure_fts5_table():
            return None

        norm_query = normalize_text(str(raw_query or "").strip()[:MAX_SEARCH_PARAM_LEN])
        tokens = _TOKEN_RE.findall(norm_query)
        if not tokens:
            return []

        fts_expr = " AND ".join(
            f'"{tok}"*' if len(tok) >= 2 else f'"{tok}"'
            for tok in tokens[:12]
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) FROM recordings_fts;")
                indexed_count = cursor.fetchone()[0]
                if indexed_count == 0 and Recording.objects.filter(
                    status=Recording.STATUS_PUBLISHED, deleted_at__isnull=True
                ).exists():
                    rebuild_fts5_index()

                cursor.execute(
                    """
                    SELECT recording_id
                    FROM recordings_fts
                    WHERE recordings_fts MATCH %s
                    ORDER BY bm25(recordings_fts)
                    LIMIT 500;
                    """,
                    [fts_expr],
                )
                return [
                    str(row[0])
                    for row in cursor.fetchall()
                    if row and _is_valid_uuid(str(row[0]))
                ]
        except DatabaseError:
            logger.warning("SQLite FTS5 query failed for %r; falling back to ORM", raw_query, exc_info=True)
            return None

    @classmethod
    def _orm_text_filter(cls, qs: QuerySet[Recording], raw_query: str) -> QuerySet[Recording]:
        """Fallback diacritic-aware & icontains filter for short/special tokens."""
        query = (raw_query or "").strip()
        if not query:
            return qs

        norm = normalize_text(query)
        terms = [query]
        if norm and norm != query.lower():
            terms.append(norm)

        q_filter = Q()
        for term in terms:
            q_filter |= (
                Q(title__icontains=term)
                | Q(catalogue_number__icontains=term)
                | Q(composer_freetext__icontains=term)
                | Q(period_genre_freetext__icontains=term)
                | Q(liturgical_season_freetext__icontains=term)
                | Q(tags__icontains=term)
                | Q(registration_notes__icontains=term)
                | Q(description__icontains=term)
                | Q(uploader__username__icontains=term)
            )
            try:
                Composer = apps.get_model("catalog", "Composer")
                if _model_has_field(Composer, "name"):
                    q_filter |= Q(composer__name__icontains=term)
            except LookupError:
                pass
            try:
                SampleSet = apps.get_model("catalog", "SampleSet")
                if _model_has_field(SampleSet, "name"):
                    q_filter |= Q(sample_sets__name__icontains=term)
            except LookupError:
                pass

        return qs.filter(q_filter).distinct()

    @classmethod
    def _apply_postgres_search(
        cls, qs: QuerySet[Recording], raw_query: str
    ) -> tuple[QuerySet[Recording], bool]:
        """Use PostgreSQL SearchVector/SearchQuery combined with icontains fallback."""
        try:
            from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
        except ImportError:
            return cls._orm_text_filter(qs, raw_query), False

        norm = normalize_text(raw_query)
        vector = (
            SearchVector("title", weight="A")
            + SearchVector("catalogue_number", weight="A")
            + SearchVector("composer_freetext", weight="A")
            + SearchVector("tags", weight="B")
            + SearchVector("registration_notes", weight="C")
            + SearchVector("description", weight="C")
        )
        try:
            Composer = apps.get_model("catalog", "Composer")
            if _model_has_field(Composer, "name"):
                vector = vector + SearchVector("composer__name", weight="A")
        except LookupError:
            pass

        pg_query = SearchQuery(raw_query, search_type="websearch")
        if norm and norm != raw_query.lower():
            pg_query = pg_query | SearchQuery(norm, search_type="plain")

        fallback_q = (
            Q(title__icontains=raw_query)
            | Q(catalogue_number__icontains=raw_query)
            | Q(composer_freetext__icontains=raw_query)
            | Q(tags__icontains=raw_query)
            | Q(description__icontains=raw_query)
        )
        qs = (
            qs.annotate(search_rank=SearchRank(vector, pg_query))
            .filter(Q(search_rank__gt=0.0) | fallback_q)
            .distinct()
        )
        return qs, True

    @classmethod
    def search(cls, params: Mapping[str, Any] | None = None) -> QuerySet[Recording]:
        """Execute full-text + structured facet search over published recordings."""
        params = params or {}
        qs = cls.base_queryset()
        ranked_ids: list[str] | None = None
        has_pg_rank = False

        raw_q = str(params.get("q") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if raw_q:
            if connection.vendor == "sqlite":
                fts_ids = cls._fts5_match_ids(raw_q)
                if fts_ids:
                    ranked_ids = fts_ids
                    qs = qs.filter(pk__in=fts_ids)
                else:
                    # Fallback for short/punctuation tokens or unindexed terms
                    qs = cls._orm_text_filter(qs, raw_q)
            elif connection.vendor == "postgresql":
                qs, has_pg_rank = cls._apply_postgres_search(qs, raw_q)
            else:
                qs = cls._orm_text_filter(qs, raw_q)

        # Resolve catalog models lazily for resilient facet filtering
        def _cat_model(name: str):
            try:
                return apps.get_model("catalog", name)
            except LookupError:
                return None

        Composer = _cat_model("Composer")
        SampleSet = _cat_model("SampleSet")
        Producer = _cat_model("Producer")
        OrganBuilder = _cat_model("OrganBuilder")
        VPOSoftware = _cat_model("VPOSoftware")
        PeriodGenre = _cat_model("PeriodGenre")
        LiturgicalSeason = _cat_model("LiturgicalSeason")

        composer_val = str(params.get("composer") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if composer_val:
            comp_q = _build_related_filter("composer", Composer, composer_val)
            if not _is_uuid(composer_val) and not composer_val.isdigit():
                comp_q |= Q(composer_freetext__icontains=composer_val)
            qs = qs.filter(comp_q)

        sample_set_val = str(params.get("sample_set") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if sample_set_val:
            qs = qs.filter(_build_related_filter("sample_sets", SampleSet, sample_set_val))

        producer_val = str(params.get("producer") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if producer_val and SampleSet is not None:
            prod_field = _get_field_safe(SampleSet, "producer")
            if prod_field is not None:
                if prod_field.is_relation:
                    rel_model = getattr(prod_field, "related_model", Producer)
                    qs = qs.filter(
                        _build_related_filter("sample_sets__producer", rel_model, producer_val)
                    )
                else:
                    qs = qs.filter(sample_sets__producer__icontains=producer_val)

        organ_builder_val = str(params.get("organ_builder") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if organ_builder_val and SampleSet is not None:
            builder_field = _get_field_safe(SampleSet, "organ_builder")
            if builder_field is not None:
                if builder_field.is_relation:
                    rel_model = getattr(builder_field, "related_model", OrganBuilder)
                    qs = qs.filter(
                        _build_related_filter(
                            "sample_sets__organ_builder", rel_model, organ_builder_val
                        )
                    )
                else:
                    qs = qs.filter(sample_sets__organ_builder__icontains=organ_builder_val)

        vpo_val = str(params.get("vpo_software") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if vpo_val:
            qs = qs.filter(_build_related_filter("vpo_software", VPOSoftware, vpo_val))

        acoustics_val = str(params.get("acoustics") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if acoustics_val:
            qs = qs.filter(acoustics=acoustics_val)

        period_val = str(params.get("period_genre") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if period_val:
            per_q = _build_related_filter("period_genre", PeriodGenre, period_val)
            if not _is_uuid(period_val) and not period_val.isdigit():
                per_q |= Q(period_genre_freetext__icontains=period_val)
            qs = qs.filter(per_q)

        season_val = str(params.get("liturgical_season") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if season_val:
            seas_q = _build_related_filter("liturgical_season", LiturgicalSeason, season_val)
            if not _is_uuid(season_val) and not season_val.isdigit():
                seas_q |= Q(liturgical_season_freetext__icontains=season_val)
            qs = qs.filter(seas_q)

        if _is_truthy(params.get("has_midi")):
            qs = qs.filter(
                media_assets__role="midi",
                media_assets__deleted_at__isnull=True,
            )

        if _is_truthy(params.get("allow_download")):
            qs = qs.filter(allow_download=True)

        uploader_val = str(params.get("uploader") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if uploader_val:
            if _is_uuid(uploader_val):
                qs = qs.filter(uploader_id=uploader_val)
            else:
                qs = qs.filter(uploader__username__iexact=uploader_val)

        tag_val = str(params.get("tag") or "").strip()[:MAX_SEARCH_PARAM_LEN]
        if tag_val:
            qs = qs.filter(tags__icontains=tag_val)

        min_dur = _safe_int(params.get("min_duration"))
        if min_dur is not None and min_dur > 0:
            qs = qs.filter(duration_sec__gte=min_dur)

        max_dur = _safe_int(params.get("max_duration"))
        if max_dur is not None and max_dur > 0:
            qs = qs.filter(duration_sec__lte=max_dur)

        qs = qs.distinct()

        # Sorting
        sort_key = str(params.get("sort") or "").strip().lower()
        if not sort_key:
            sort_key = "relevance" if raw_q else "newest"

        if sort_key == "relevance" and ranked_ids:
            whens = [When(pk=rid, then=Value(idx)) for idx, rid in enumerate(ranked_ids)]
            qs = qs.annotate(
                _fts_order=Case(*whens, default=Value(len(ranked_ids)), output_field=IntegerField())
            ).order_by("_fts_order", "-published_at", "-created_at")
        elif sort_key == "relevance" and has_pg_rank:
            qs = qs.order_by("-search_rank", "-published_at", "-created_at")
        elif sort_key == "most_played":
            qs = qs.order_by("-play_count", "-published_at", "-created_at")
        elif sort_key == "most_reacted":
            qs = qs.order_by("-reaction_count", "-published_at", "-created_at")
        elif sort_key == "most_discussed":
            qs = qs.order_by("-comment_count", "-published_at", "-created_at")
        elif sort_key == "duration_asc":
            qs = qs.order_by("duration_sec", "-published_at")
        elif sort_key == "duration_desc":
            qs = qs.order_by("-duration_sec", "-published_at")
        else:
            qs = qs.order_by("-published_at", "-created_at")

        return qs
