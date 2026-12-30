"""Domain services for the community forum: category bootstrap, auto-threads, tree builder, posting."""
from __future__ import annotations

import inspect
import logging
from typing import Any

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, models, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.text import slugify

from apps.core.antispam import check_rate_limit
from apps.core.markdown_utils import strip_external_links_if_tl0
from apps.core.models import ModerationItem, SiteConfig
from apps.core.spam_classifier import classify_tl0_content
from apps.forum.models import ForumCategory, ForumPost, ForumTopic

logger = logging.getLogger(__name__)

MAX_POST_BODY_LENGTH = 50_000

DEFAULT_CATEGORIES: tuple[dict[str, Any], ...] = (
    {
        "name": "Concert Hall Discussions",
        "slug": "concert-hall-discussions",
        "description": (
            "Auto-created discussion threads for Concert Hall recordings — "
            "share feedback on registration, acoustics, tempo, and interpretation."
        ),
        "position": 1,
        "is_recording_category": True,
        "is_sample_set_category": False,
    },
    {
        "name": "Organ Sample Sets",
        "slug": "organ-sample-sets",
        "description": (
            "Dedicated threads for virtual pipe organ sample sets, dispositions, "
            "voicing adjustments, and new releases."
        ),
        "position": 2,
        "is_recording_category": False,
        "is_sample_set_category": True,
    },
    {
        "name": "Hauptwerk, GrandOrgue & VPO Tech",
        "slug": "hauptwerk-grandorgue-vpo-tech",
        "description": (
            "VPO software configuration, MIDI routing, impulse responses, "
            "temperaments, and troubleshooting."
        ),
        "position": 3,
        "is_recording_category": False,
        "is_sample_set_category": False,
    },
    {
        "name": "Consoles & Audio Hardware",
        "slug": "consoles-audio-hardware",
        "description": (
            "MIDI organ consoles, manuals, pedalboards, audio interfaces, "
            "monitors, headphones, and room acoustics."
        ),
        "position": 4,
        "is_recording_category": False,
        "is_sample_set_category": False,
    },
    {
        "name": "General Organ & Music Talk",
        "slug": "general-organ-music-talk",
        "description": (
            "Pipe organ history, repertoire, composers, sheet music, "
            "and community news."
        ),
        "position": 5,
        "is_recording_category": False,
        "is_sample_set_category": False,
    },
)


def is_user_moderator(user) -> bool:
    """Return True if user has moderator or admin privileges."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    if getattr(user, "is_moderator", False):
        return True
    return getattr(user, "role", "") in ("moderator", "admin")


def ensure_default_categories() -> dict[str, ForumCategory]:
    """Idempotently create the default Virtual Pipe Organ forum categories."""
    categories: dict[str, ForumCategory] = {}
    for spec in DEFAULT_CATEGORIES:
        cat = (
            ForumCategory.objects.filter(slug=spec["slug"]).first()
            or ForumCategory.objects.filter(name=spec["name"]).first()
        )
        if cat is None:
            try:
                cat = ForumCategory.objects.create(**spec)
            except IntegrityError:
                cat = (
                    ForumCategory.objects.filter(slug=spec["slug"]).first()
                    or ForumCategory.objects.filter(name=spec["name"]).get()
                )
        else:
            changed_fields: list[str] = []
            if spec["is_recording_category"] and not cat.is_recording_category:
                cat.is_recording_category = True
                changed_fields.append("is_recording_category")
            if spec["is_sample_set_category"] and not cat.is_sample_set_category:
                cat.is_sample_set_category = True
                changed_fields.append("is_sample_set_category")
            if changed_fields:
                cat.save(update_fields=changed_fields)
        categories[spec["slug"]] = cat
    return categories


def _resolve_system_author(preferred_obj=None):
    """Find an author user from an object's attributes or fall back to an admin/earliest user."""
    if preferred_obj is not None:
        for attr in ("uploader", "submitted_by", "created_by", "author", "owner", "user"):
            candidate = getattr(preferred_obj, attr, None)
            if candidate is not None:
                return candidate

    User = get_user_model()
    return (
        User.objects.filter(is_superuser=True).order_by("date_joined").first()
        or User.objects.filter(is_staff=True).order_by("date_joined").first()
        or User.objects.order_by("date_joined").first()
    )


def _format_recording_opening_post(recording) -> str:
    """Compose the Markdown opening post for an auto-created recording discussion thread."""
    title = getattr(recording, "title", None) or str(recording)
    lines = [f"### {title}"]

    meta_parts: list[str] = []
    composer = getattr(recording, "composer_display", None) or getattr(recording, "composer", None)
    if composer:
        meta_parts.append(f"**Composer:** {composer}")
    catalogue_number = getattr(recording, "catalogue_number", "")
    if catalogue_number:
        meta_parts.append(f"**Catalogue:** {catalogue_number}")
    organ_display = getattr(recording, "organ_display", "")
    if organ_display:
        meta_parts.append(f"**Organ / Sample Set:** {organ_display}")
    vpo_software = getattr(recording, "vpo_software", None)
    if vpo_software:
        meta_parts.append(f"**VPO:** {vpo_software}")
    uploader = getattr(recording, "uploader", None)
    if uploader:
        meta_parts.append(f"**Organist:** {getattr(uploader, 'username', str(uploader))}")

    if meta_parts:
        lines.append(" · ".join(meta_parts))

    notes = (
        getattr(recording, "description", "")
        or getattr(recording, "registration_notes", "")
        or ""
    ).strip()
    if notes:
        lines.append(notes)

    if hasattr(recording, "get_absolute_url"):
        try:
            rec_url = recording.get_absolute_url()
            if rec_url:
                lines.append(f"[Listen in the Concert Hall]({rec_url})")
        except Exception:
            pass

    if len(lines) == 1:
        lines.append("Share your thoughts on registration, acoustics, and interpretation below.")

    return "\n\n".join(lines)


def _format_sample_set_opening_post(sample_set) -> str:
    """Compose the Markdown opening post for an auto-created sample set discussion thread."""
    name = getattr(sample_set, "name", None) or str(sample_set)
    lines = [f"### {name}"]

    meta_parts: list[str] = []
    producer = getattr(sample_set, "producer", "")
    if producer:
        meta_parts.append(f"**Producer:** {producer}")
    organ_builder = getattr(sample_set, "organ_builder", "")
    if organ_builder:
        meta_parts.append(f"**Organ Builder:** {organ_builder}")
    location_display = getattr(sample_set, "location_display", "") or getattr(sample_set, "location", "")
    if location_display:
        meta_parts.append(f"**Location:** {location_display}")
    if getattr(sample_set, "manuals", None) or getattr(sample_set, "stops", None):
        spec_bits = []
        if getattr(sample_set, "manuals", None):
            spec_bits.append(f"{sample_set.manuals}M")
        if getattr(sample_set, "stops", None):
            spec_bits.append(f"{sample_set.stops} stops")
        meta_parts.append(f"**Disposition:** {' / '.join(spec_bits)}")

    if meta_parts:
        lines.append(" · ".join(meta_parts))

    description = (getattr(sample_set, "description", "") or "").strip()
    if description:
        lines.append(description)

    if hasattr(sample_set, "get_absolute_url"):
        try:
            url = sample_set.get_absolute_url()
            if url:
                lines.append(f"[View Sample Set Details]({url})")
        except Exception:
            pass

    if len(lines) == 1:
        lines.append("Discuss voicing, registration tips, surround mixes, and recordings on this organ.")

    return "\n\n".join(lines)


def ensure_recording_topic(recording) -> ForumTopic:
    """Idempotently ensure a Recording has its linked ForumTopic + opening summary post."""
    existing = ForumTopic.objects.filter(recording=recording).first()
    if existing is not None:
        return existing

    category = ForumCategory.objects.filter(is_recording_category=True).first()
    if category is None:
        ensure_default_categories()
        category = ForumCategory.objects.filter(is_recording_category=True).first()
        if category is None:
            category = ForumCategory.objects.order_by("position", "name").first()

    author = _resolve_system_author(recording)
    if author is None:
        raise ValueError("Cannot create recording forum topic without an author user.")

    raw_title = (getattr(recording, "title", None) or str(recording)).strip()
    topic_title = raw_title[:240] or "Concert Hall Recording"
    opening_body = _format_recording_opening_post(recording)

    with transaction.atomic():
        topic, created = ForumTopic.objects.get_or_create(
            recording=recording,
            defaults={
                "category": category,
                "title": topic_title,
                "slug": slugify(topic_title)[:250],
                "author": author,
                "post_count": 0,
                "last_post_at": timezone.now(),
            },
        )
        if created or not topic.posts.exists():
            opening_post = ForumPost.objects.create(
                topic=topic,
                parent=None,
                depth=0,
                author=author,
                body_markdown=opening_body,
            )
            ForumTopic.objects.filter(pk=topic.pk).update(
                post_count=1,
                last_post_at=opening_post.created_at,
            )
            topic.post_count = 1
            topic.last_post_at = opening_post.created_at

    return topic


def ensure_sample_set_topic(sample_set) -> ForumTopic:
    """Idempotently ensure a SampleSet has its linked ForumTopic + opening summary post."""
    existing = ForumTopic.objects.filter(sample_set=sample_set).first()
    if existing is not None:
        return existing

    category = ForumCategory.objects.filter(is_sample_set_category=True).first()
    if category is None:
        ensure_default_categories()
        category = ForumCategory.objects.filter(is_sample_set_category=True).first()
        if category is None:
            category = ForumCategory.objects.order_by("position", "name").first()

    author = _resolve_system_author(sample_set)
    if author is None:
        raise ValueError("Cannot create sample set forum topic without an author user.")

    name = (getattr(sample_set, "name", None) or str(sample_set)).strip()
    topic_title = f"{name} — Sample Set Discussion"[:240]
    opening_body = _format_sample_set_opening_post(sample_set)

    with transaction.atomic():
        topic, created = ForumTopic.objects.get_or_create(
            sample_set=sample_set,
            defaults={
                "category": category,
                "title": topic_title,
                "slug": slugify(topic_title)[:250],
                "author": author,
                "post_count": 0,
                "last_post_at": timezone.now(),
            },
        )
        if created or not topic.posts.exists():
            opening_post = ForumPost.objects.create(
                topic=topic,
                parent=None,
                depth=0,
                author=author,
                body_markdown=opening_body,
            )
            ForumTopic.objects.filter(pk=topic.pk).update(
                post_count=1,
                last_post_at=opening_post.created_at,
            )
            topic.post_count = 1
            topic.last_post_at = opening_post.created_at

    return topic


def build_post_tree(
    posts_qs,
    *,
    include_pending_for_user=None,
    is_moderator: bool = False,
    max_depth: int = 12,
) -> list[dict[str, Any]]:
    """Build an O(N) nested tree of forum posts with cycle and recursion protection.

    Returns a list of root node dicts:
        ``[{"post": post, "children": [...], "is_deleted_placeholder": bool, "visual_depth": int}]``

    - Soft-deleted posts with NO visible descendants are pruned.
    - Soft-deleted posts that STILL have visible descendants remain as
      ``[deleted comment]`` placeholders (``is_deleted_placeholder=True``) so
      thread hierarchy and indentation stay intact.
    - Pending-moderation posts are visible only to moderators or their own author.
    - Orphaned replies (parent hard-deleted or absent from ``posts_qs``) attach
      cleanly at the root level rather than disappearing.
    - Parent cycles (e.g. ``a -> b -> a``) are broken cleanly without dropping posts.
    - Tree nesting is capped at ``max_depth`` (default 12), attaching deeper replies
      as flat siblings at ``max_depth`` so recursive templates never hit ``RecursionError``.
    """
    posts = list(posts_qs)
    viewer_pk = getattr(include_pending_for_user, "pk", None)

    node_map: dict[Any, dict[str, Any]] = {}
    ordered_nodes: list[dict[str, Any]] = []

    for post in posts:
        is_deleted = post.deleted_at is not None
        is_hidden_pending = bool(
            post.is_pending_mod
            and not is_moderator
            and (viewer_pk is None or viewer_pk != post.author_id)
        )
        node: dict[str, Any] = {
            "post": post,
            "children": [],
            "is_deleted_placeholder": is_deleted,
            "_hidden_pending": is_hidden_pending,
            "visual_depth": post.visual_depth,
        }
        node_map[post.id] = node
        ordered_nodes.append(node)

    roots: list[dict[str, Any]] = []
    attached_parent: dict[Any, Any] = {}

    def _creates_cycle(child_id: Any, candidate_parent_id: Any) -> bool:
        curr = candidate_parent_id
        seen: set[Any] = set()
        while curr is not None:
            if curr == child_id:
                return True
            if curr in seen:
                return True
            seen.add(curr)
            curr = attached_parent.get(curr)
        return False

    for node in ordered_nodes:
        post = node["post"]
        parent_id = post.parent_id
        if (
            parent_id
            and parent_id != post.id
            and parent_id in node_map
            and not _creates_cycle(post.id, parent_id)
        ):
            node_map[parent_id]["children"].append(node)
            attached_parent[post.id] = parent_id
        else:
            roots.append(node)

    effective_max_depth = max(0, int(max_depth))
    visited: set[Any] = set()

    def _flatten_subtree(start_node: dict[str, Any], flat_visual_depth: int) -> list[dict[str, Any]]:
        """Iteratively flatten a deep subtree into visible siblings at max_depth."""
        flattened: list[dict[str, Any]] = []
        stack: list[dict[str, Any]] = [start_node]
        while stack:
            curr = stack.pop()
            curr_id = curr["post"].id
            if curr_id in visited:
                continue
            visited.add(curr_id)
            raw_children = curr["children"]
            curr["children"] = []
            # Push in reverse order to preserve pre-order sibling sequence
            for child in reversed(raw_children):
                stack.append(child)
            is_visible = not curr["is_deleted_placeholder"] and not curr.get("_hidden_pending", False)
            curr.pop("_hidden_pending", None)
            if is_visible:
                curr["visual_depth"] = flat_visual_depth
                flattened.append(curr)
        return flattened

    def _prune_and_assign_depth(nodes_list: list[dict[str, Any]], level: int) -> list[dict[str, Any]]:
        kept: list[dict[str, Any]] = []
        capped_depth = min(level, 5)
        for node in nodes_list:
            post_id = node["post"].id
            if post_id in visited:
                continue
            if level >= effective_max_depth:
                kept.extend(_flatten_subtree(node, capped_depth))
                continue
            visited.add(post_id)
            node["children"] = _prune_and_assign_depth(node["children"], level + 1)
            is_visible = not node["is_deleted_placeholder"] and not node.get("_hidden_pending", False)
            node.pop("_hidden_pending", None)
            if is_visible:
                node["visual_depth"] = capped_depth
                kept.append(node)
            elif node["children"]:
                node["is_deleted_placeholder"] = True
                node["visual_depth"] = capped_depth
                kept.append(node)
        return kept

    return _prune_and_assign_depth(roots, 0)


def _safe_notify(
    *,
    recipient,
    actor,
    kind: str,
    title: str,
    url: str,
    body: str = "",
) -> None:
    """Lazily invoke apps.interactions.services.notify safely."""
    if recipient is None or actor is None:
        return
    if getattr(recipient, "pk", None) == getattr(actor, "pk", None):
        return
    if getattr(recipient, "deleted_at", None) is not None or not getattr(recipient, "is_active", True):
        return

    try:
        from apps.interactions.services import notify
    except ImportError:
        return

    try:
        sig = inspect.signature(notify)
        params = sig.parameters
        if {"recipient", "kind", "title", "message", "link_url", "actor"}.issubset(params.keys()):
            notify(
                recipient=recipient,
                kind=kind,
                title=title,
                message=body,
                link_url=url,
                actor=actor,
            )
            return

        kwargs: dict[str, Any] = {}
        if "recipient" in params:
            kwargs["recipient"] = recipient
        elif "user" in params:
            kwargs["user"] = recipient
        if "actor" in params:
            kwargs["actor"] = actor
        if "kind" in params:
            kwargs["kind"] = kind
        if "title" in params:
            kwargs["title"] = title
        if "message" in params:
            kwargs["message"] = body
        if "link_url" in params:
            kwargs["link_url"] = url
        elif "url" in params:
            kwargs["url"] = url
        notify(**kwargs)
    except Exception:
        logger.exception("Failed sending forum notification to user %s", getattr(recipient, "pk", "?"))


def _update_recording_comment_count(recording_id, delta: int) -> None:
    """Safely increment or decrement Recording.comment_count when a topic is linked to a recording."""
    if not recording_id or delta == 0:
        return
    try:
        Recording = apps.get_model("recordings", "Recording")
    except LookupError:
        return

    field_names = {f.name for f in Recording._meta.get_fields() if hasattr(f, "name")}
    if "comment_count" not in field_names:
        return

    if delta > 0:
        Recording.objects.filter(pk=recording_id).update(comment_count=F("comment_count") + delta)
    else:
        rec = Recording.objects.filter(pk=recording_id).only("pk", "comment_count").first()
        if rec is not None:
            new_val = max(0, int(rec.comment_count or 0) + delta)
            Recording.objects.filter(pk=recording_id).update(comment_count=new_val)


def create_forum_post(
    topic: ForumTopic,
    author,
    body_markdown: str,
    parent: ForumPost | None = None,
    request=None,
) -> tuple[ForumPost | None, str]:
    """Create a forum post or nested reply with full moderation, rate-limit, and trust checks.

    Returns ``(post, message)``:
    - On failure: ``(None, error_message)``
    - On success: ``(post, optional_notice_message)`` (empty string if normal publish)
    """
    if author is None or not getattr(author, "is_authenticated", False):
        return None, "You must be logged in to post."

    if getattr(author, "is_banned", False) or getattr(author, "deleted_at", None) is not None:
        return None, "Your account cannot post in the forum."

    if topic.deleted_at is not None:
        return None, "This discussion topic is no longer available."

    is_mod = is_user_moderator(author)
    if topic.is_locked and not is_mod:
        return None, "This topic is locked and no longer accepts new replies."

    cleaned_raw = (body_markdown or "").strip()
    if not cleaned_raw:
        return None, "Please enter a message before posting."
    if len(cleaned_raw) > MAX_POST_BODY_LENGTH:
        return None, f"Post is too long (maximum {MAX_POST_BODY_LENGTH:,} characters)."

    if parent is not None:
        if parent.topic_id != topic.id:
            return None, "Invalid parent post for this topic."
        if parent.deleted_at is not None and not is_mod:
            return None, "Cannot reply to a deleted post."
        if parent.is_pending_mod and not is_mod:
            return None, "Cannot reply to a post awaiting moderation."

    # Sliding-window rate limiting
    trust_level = int(getattr(author, "trust_level", 0) or 0)
    if not is_mod:
        post_limit = 5 if trust_level == 0 else 20
        if not check_rate_limit("forum_post", str(author.pk), limit=post_limit, window_seconds=300):
            return None, "You are posting too quickly. Please wait a few minutes before replying again."

    # TL0 external-link protection
    had_links, sanitized_body = strip_external_links_if_tl0(author, cleaned_raw)
    if not sanitized_body.strip():
        return None, "Post content cannot consist solely of external links for Trust Level 0 accounts."

    depth = min((parent.depth or 0) + 1, 32) if parent is not None else 0

    site_config = SiteConfig.get_solo()
    blanket_tl0_hold = (
        not is_mod
        and trust_level == 0
        and bool(site_config.hold_tl0_posts_for_mod)
    )

    spam_verdict = None
    if (
        not is_mod
        and trust_level == 0
        and getattr(settings, "SPAM_AI_CHECK_TL0_COMMENTS", True)
    ):
        spam_verdict = classify_tl0_content(
            cleaned_raw,
            content_type="comment",
            subject=topic.title,
            author=author,
        )

    is_ai_spam = bool(spam_verdict and spam_verdict.is_spam)
    is_pending_mod = blanket_tl0_hold or is_ai_spam

    with transaction.atomic():
        post = ForumPost.objects.create(
            topic=topic,
            parent=parent,
            depth=depth,
            author=author,
            body_markdown=sanitized_body,
            is_pending_mod=is_pending_mod,
        )

        if is_pending_mod:
            if is_ai_spam and spam_verdict is not None:
                ModerationItem.objects.create(
                    reason=ModerationItem.Reason.AI_SPAM,
                    status=ModerationItem.Status.PENDING,
                    target_type=ModerationItem.TargetType.FORUM_POST,
                    target_id=str(post.id),
                    reported_by=author,
                    details=(
                        f"[{spam_verdict.layer} score={spam_verdict.score:.2f}] "
                        f"{spam_verdict.reason}\n\n{cleaned_raw[:300]}"
                    ),
                )
            else:
                ModerationItem.objects.create(
                    reason=ModerationItem.Reason.TL0_HOLD,
                    status=ModerationItem.Status.PENDING,
                    target_type=ModerationItem.TargetType.FORUM_POST,
                    target_id=str(post.id),
                    reported_by=author,
                    details=f"TL0 forum post in '{topic.title[:120]}': {sanitized_body[:240]}",
                )
        else:
            ForumTopic.objects.filter(pk=topic.pk).update(
                post_count=F("post_count") + 1,
                last_post_at=post.created_at,
            )
            topic.post_count = (topic.post_count or 0) + 1
            topic.last_post_at = post.created_at

            if topic.recording_id:
                _update_recording_comment_count(topic.recording_id, +1)

    # Notifications & trust-level check (outside atomic write)
    if not is_pending_mod:
        post_url = post.get_absolute_url()
        snippet = sanitized_body[:160]

        if parent is not None:
            if not parent.is_anonymized:
                _safe_notify(
                    recipient=parent.author,
                    actor=author,
                    kind="reply",
                    title=f"{author.username} replied to your post in '{topic.title[:80]}'",
                    url=post_url,
                    body=snippet,
                )
        else:
            target_recipient = None
            notif_kind = "reply"
            if topic.recording_id:
                try:
                    rec = topic.recording
                    if rec is not None:
                        target_recipient = getattr(rec, "uploader", None)
                        notif_kind = "recording_comment"
                except Exception:
                    target_recipient = None
            if target_recipient is None:
                target_recipient = topic.author

            _safe_notify(
                recipient=target_recipient,
                actor=author,
                kind=notif_kind,
                title=f"{author.username} replied in '{topic.title[:80]}'",
                url=post_url,
                body=snippet,
            )

        try:
            from apps.accounts.services import maybe_promote_trust_level

            maybe_promote_trust_level(author)
        except Exception:
            logger.exception("Failed trust-level promotion check after forum post for user %s", author.pk)

    if is_pending_mod:
        return post, "Your post has been submitted and is awaiting moderator review."
    if had_links:
        return (
            post,
            "Posted! External links were removed because Trust Level 1 is required to post links.",
        )
    return post, ""
