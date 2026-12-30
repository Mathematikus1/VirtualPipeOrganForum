"""Views for the Virtual Pipe Organ community forum."""
from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.core.antispam import validate_honeypot_and_timing, verify_captcha
from apps.core.markdown_utils import strip_external_links_if_tl0
from apps.core.models import AuditLog
from apps.forum.forms import TopicCreateForm
from apps.forum.models import ForumCategory, ForumPost, ForumTopic
from apps.forum.services import (
    _update_recording_comment_count,
    build_post_tree,
    create_forum_post,
    ensure_default_categories,
    is_user_moderator,
)


def _safe_next_url(request: HttpRequest, fallback: str) -> str:
    """Validate and return a safe local redirect target from POST/GET `next`."""
    candidate = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if candidate and url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return fallback


@require_GET
def index(request: HttpRequest) -> HttpResponse:
    """Forum home: category cards plus latest active topics across all boards."""
    if not ForumCategory.objects.exists():
        ensure_default_categories()

    can_moderate = is_user_moderator(request.user)
    topic_count_filter = Q(topics__deleted_at__isnull=True)
    if not can_moderate:
        if request.user.is_authenticated:
            topic_count_filter &= Q(topics__post_count__gt=0) | Q(topics__author=request.user)
        else:
            topic_count_filter &= Q(topics__post_count__gt=0)

    categories = (
        ForumCategory.objects.annotate(
            active_topic_count=Count("topics", filter=topic_count_filter, distinct=True),
            active_post_count=Coalesce(
                Sum("topics__post_count", filter=Q(topics__deleted_at__isnull=True)),
                0,
            ),
        )
        .order_by("position", "name")
    )

    latest_topics_qs = (
        ForumTopic.objects.filter(deleted_at__isnull=True)
        .annotate(
            visible_post_count=Count(
                "posts",
                filter=Q(posts__deleted_at__isnull=True, posts__is_pending_mod=False),
            )
        )
        .select_related("category", "author", "recording", "sample_set")
    )
    if not can_moderate:
        if request.user.is_authenticated:
            latest_topics_qs = latest_topics_qs.filter(
                Q(visible_post_count__gt=0) | Q(author=request.user)
            )
        else:
            latest_topics_qs = latest_topics_qs.filter(visible_post_count__gt=0)

    latest_topics = latest_topics_qs.order_by("-is_pinned", "-last_post_at")[:25]

    return render(
        request,
        "forum/index.html",
        {
            "categories": categories,
            "latest_topics": latest_topics,
        },
    )


@require_GET
def category_detail(request: HttpRequest, slug: str) -> HttpResponse:
    """Board view: paginated topics in a category (pinned first, then last_post_at desc)."""
    category = get_object_or_404(ForumCategory, slug=slug)
    query = (request.GET.get("q") or "").strip()

    can_moderate = is_user_moderator(request.user)
    topics_qs = (
        ForumTopic.objects.filter(category=category, deleted_at__isnull=True)
        .annotate(
            visible_post_count=Count(
                "posts",
                filter=Q(posts__deleted_at__isnull=True, posts__is_pending_mod=False),
            )
        )
        .select_related("author", "recording", "sample_set")
    )
    if not can_moderate:
        if request.user.is_authenticated:
            topics_qs = topics_qs.filter(
                Q(visible_post_count__gt=0) | Q(author=request.user)
            )
        else:
            topics_qs = topics_qs.filter(visible_post_count__gt=0)
    topics_qs = topics_qs.order_by("-is_pinned", "-last_post_at")
    if query:
        topics_qs = topics_qs.filter(title__icontains=query)

    paginator = Paginator(topics_qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "forum/category_detail.html",
        {
            "category": category,
            "page_obj": page_obj,
            "query": query,
        },
    )


@login_required
def topic_create(request: HttpRequest) -> HttpResponse:
    """Create a new forum discussion topic with Markdown opening post and anti-spam checks."""
    if not ForumCategory.objects.exists():
        ensure_default_categories()

    initial: dict = {}
    preselected_slug = (request.GET.get("category") or "").strip()
    if preselected_slug:
        cat = ForumCategory.objects.filter(slug=preselected_slug).first()
        if cat is not None:
            initial["category"] = cat.pk
    else:
        default_cat = (
            ForumCategory.objects.filter(is_recording_category=False, is_sample_set_category=False)
            .order_by("position", "name")
            .first()
            or ForumCategory.objects.order_by("position", "name").first()
        )
        if default_cat is not None:
            initial["category"] = default_cat.pk

    form = TopicCreateForm(request.POST or None, initial=initial)
    is_mod = is_user_moderator(request.user)

    if request.method == "POST":
        antispam_error = ""
        hp_ok, hp_msg = validate_honeypot_and_timing(request, min_seconds=1.5)
        if not hp_ok:
            antispam_error = hp_msg or _("Automated submission detected. Please try again.")
        elif not is_mod and int(getattr(request.user, "trust_level", 0) or 0) == 0:
            cap_ok, cap_msg = verify_captcha(request)
            if not cap_ok:
                antispam_error = cap_msg or _("Please complete the anti-bot verification challenge.")

        if antispam_error:
            form.add_error(None, antispam_error)
        elif form.is_valid():
            category = form.cleaned_data["category"]
            _title_had_links, sanitized_title = strip_external_links_if_tl0(
                request.user,
                form.cleaned_data["title"].strip(),
            )
            title = sanitized_title.strip()[:250]
            body_markdown = form.cleaned_data["body_markdown"]

            if not title:
                form.add_error("title", _("Topic title cannot consist solely of external links."))
            else:
                created_topic = None
                post = None
                notice = ""

                with transaction.atomic():
                    created_topic = ForumTopic.objects.create(
                        category=category,
                        title=title,
                        slug=slugify(title)[:250],
                        author=request.user,
                        post_count=0,
                        last_post_at=timezone.now(),
                    )
                    post, notice = create_forum_post(
                        topic=created_topic,
                        author=request.user,
                        body_markdown=body_markdown,
                        parent=None,
                        request=request,
                    )
                    if post is None:
                        transaction.set_rollback(True)

                if post is None:
                    form.add_error(None, notice or _("Unable to create topic right now."))
                else:
                    if notice:
                        messages.info(request, notice)
                    else:
                        messages.success(request, _("Discussion topic created."))
                    return redirect(created_topic.get_absolute_url())

    return render(
        request,
        "forum/topic_create.html",
        {
            "form": form,
            "is_tl0": not is_mod and int(getattr(request.user, "trust_level", 0) or 0) == 0,
        },
    )


@require_GET
def topic_detail(request: HttpRequest, pk) -> HttpResponse:
    """Render a forum topic with optional Recording/SampleSet banner and full nested reply tree."""
    topic = get_object_or_404(
        ForumTopic.objects.select_related(
            "category",
            "author",
            "recording",
            "recording__composer",
            "sample_set",
        ).prefetch_related("recording__sample_sets"),
        pk=pk,
    )
    can_moderate = is_user_moderator(request.user)
    if topic.deleted_at is not None and not can_moderate:
        raise Http404(_("Topic not found."))

    posts_qs = topic.posts.select_related("author").order_by("created_at")
    post_tree = build_post_tree(
        posts_qs,
        include_pending_for_user=request.user if request.user.is_authenticated else None,
        is_moderator=can_moderate,
    )

    linked_recording = None
    if topic.recording_id:
        try:
            rec = topic.recording
            if rec is not None and getattr(rec, "deleted_at", None) is None:
                is_rec_owner = bool(
                    request.user.is_authenticated and rec.uploader_id == request.user.id
                )
                if getattr(rec, "status", None) == "published" or is_rec_owner or can_moderate:
                    linked_recording = rec
        except Exception:
            linked_recording = None

    linked_sample_set = None
    if topic.sample_set_id:
        try:
            ss = topic.sample_set
            if ss is not None and getattr(ss, "deleted_at", None) is None:
                is_ss_owner = bool(
                    request.user.is_authenticated and ss.created_by_id == request.user.id
                )
                if not getattr(ss, "is_pending_mod", False) or is_ss_owner or can_moderate:
                    linked_sample_set = ss
        except Exception:
            linked_sample_set = None

    return render(
        request,
        "forum/topic_detail.html",
        {
            "topic": topic,
            "post_tree": post_tree,
            "next_url": topic.get_absolute_url(),
            "can_moderate": can_moderate,
            "linked_recording": linked_recording,
            "linked_sample_set": linked_sample_set,
        },
    )


@login_required
@require_POST
def post_reply(request: HttpRequest, pk) -> HttpResponse:
    """Post a top-level or nested reply to a ForumTopic, returning to `next` if provided."""
    topic = get_object_or_404(ForumTopic, pk=pk, deleted_at__isnull=True)
    next_url = _safe_next_url(request, topic.get_absolute_url())

    hp_ok, hp_msg = validate_honeypot_and_timing(request, min_seconds=0)
    if not hp_ok:
        messages.error(request, hp_msg or _("Submission rejected by anti-spam filter."))
        return redirect(next_url)

    parent = None
    parent_id = (request.POST.get("parent_id") or "").strip()
    if parent_id:
        try:
            parent_uuid = uuid.UUID(parent_id)
        except (ValueError, TypeError):
            messages.error(request, _("The post you are replying to could not be found."))
            return redirect(next_url)

        parent_qs = ForumPost.objects.filter(
            pk=parent_uuid,
            topic=topic,
        )
        if not is_user_moderator(request.user):
            parent_qs = parent_qs.filter(
                deleted_at__isnull=True,
                is_pending_mod=False,
            )
        parent = parent_qs.first()
        if parent is None:
            messages.error(request, _("The post you are replying to could not be found."))
            return redirect(next_url)

    body_markdown = request.POST.get("body_markdown") or ""
    post, notice = create_forum_post(
        topic=topic,
        author=request.user,
        body_markdown=body_markdown,
        parent=parent,
        request=request,
    )

    if post is None:
        messages.error(request, notice or _("Unable to post reply."))
        return redirect(next_url)

    if notice:
        messages.info(request, notice)
    else:
        messages.success(request, _("Reply posted."))

    target = f"{next_url}#post-{post.pk}" if "#" not in next_url else next_url
    return redirect(target)


@login_required
@require_POST
def post_delete(request: HttpRequest, pk) -> HttpResponse:
    """Soft-delete a forum post (permitted for post author or moderators) and log to AuditLog."""
    post = get_object_or_404(ForumPost.objects.select_related("topic", "author"), pk=pk)
    is_mod = is_user_moderator(request.user)

    if post.author_id != request.user.id and not is_mod:
        raise PermissionDenied(_("You do not have permission to delete this post."))

    next_url = _safe_next_url(request, post.topic.get_absolute_url())

    if post.deleted_at is None:
        now = timezone.now()
        with transaction.atomic():
            post.deleted_at = now
            post.save(update_fields=["deleted_at"])

            if not post.is_pending_mod:
                topic = post.topic
                new_count = max(0, int(topic.post_count or 0) - 1)
                ForumTopic.objects.filter(pk=topic.pk).update(post_count=new_count)
                if topic.recording_id:
                    _update_recording_comment_count(topic.recording_id, -1)

        AuditLog.record(
            actor=request.user,
            action="forum.post_delete",
            target_type="forum_post",
            target_id=str(post.pk),
            summary=(
                f"Soft-deleted forum post {post.pk} in topic '{post.topic.title[:80]}' "
                f"(by {'moderator' if is_mod and post.author_id != request.user.id else 'author'})."
            ),
            metadata={
                "topic_id": str(post.topic_id),
                "author_id": str(post.author_id),
                "by_moderator": bool(is_mod and post.author_id != request.user.id),
            },
            request=request,
        )
        messages.success(request, _("Post deleted."))
    else:
        messages.info(request, _("That post was already deleted."))

    return redirect(next_url)


@login_required
@require_POST
def topic_moderate(request: HttpRequest, pk) -> HttpResponse:
    """Moderator controls for a topic: toggle pin, toggle lock, soft-delete, or restore."""
    if not is_user_moderator(request.user):
        raise PermissionDenied(_("Moderator privileges are required."))

    topic = get_object_or_404(ForumTopic.objects.select_related("category"), pk=pk)
    action = (request.POST.get("action") or "").strip().lower()
    fallback_url = topic.get_absolute_url()

    if action in ("pin", "toggle_pin"):
        topic.is_pinned = not topic.is_pinned
        topic.save(update_fields=["is_pinned"])
        verb = "pinned" if topic.is_pinned else "unpinned"
        AuditLog.record(
            actor=request.user,
            action=f"forum.topic_{verb}",
            target_type="forum_topic",
            target_id=str(topic.pk),
            summary=f"Moderator {verb} topic '{topic.title[:100]}'.",
            metadata={"is_pinned": topic.is_pinned},
            request=request,
        )
        messages.success(request, _("Topic pinned.") if topic.is_pinned else _("Topic unpinned."))
        return redirect(_safe_next_url(request, fallback_url))

    if action in ("lock", "toggle_lock"):
        topic.is_locked = not topic.is_locked
        topic.save(update_fields=["is_locked"])
        verb = "locked" if topic.is_locked else "unlocked"
        AuditLog.record(
            actor=request.user,
            action=f"forum.topic_{verb}",
            target_type="forum_topic",
            target_id=str(topic.pk),
            summary=f"Moderator {verb} topic '{topic.title[:100]}'.",
            metadata={"is_locked": topic.is_locked},
            request=request,
        )
        messages.success(request, _("Topic locked.") if topic.is_locked else _("Topic unlocked."))
        return redirect(_safe_next_url(request, fallback_url))

    if action in ("delete", "soft_delete"):
        if topic.deleted_at is None:
            topic.deleted_at = timezone.now()
            topic.save(update_fields=["deleted_at"])
            AuditLog.record(
                actor=request.user,
                action="forum.topic_delete",
                target_type="forum_topic",
                target_id=str(topic.pk),
                summary=f"Moderator soft-deleted topic '{topic.title[:100]}'.",
                metadata={"category_slug": topic.category.slug},
                request=request,
            )
            messages.warning(request, _("Topic soft-deleted."))
        return redirect(_safe_next_url(request, topic.category.get_absolute_url()))

    if action == "restore":
        if topic.deleted_at is not None:
            topic.deleted_at = None
            topic.save(update_fields=["deleted_at"])
            AuditLog.record(
                actor=request.user,
                action="forum.topic_restore",
                target_type="forum_topic",
                target_id=str(topic.pk),
                summary=f"Moderator restored topic '{topic.title[:100]}'.",
                metadata={"category_slug": topic.category.slug},
                request=request,
            )
            messages.success(request, _("Topic restored."))
        return redirect(_safe_next_url(request, fallback_url))

    messages.error(request, _("Unknown moderation action."))
    return redirect(_safe_next_url(request, fallback_url))
