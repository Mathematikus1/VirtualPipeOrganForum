"""HTTP GET smoke tests across all primary routes and user roles (zero 500s)."""
from __future__ import annotations

import pytest
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Composer, SampleSet
from apps.forum.models import ForumTopic
from apps.forum.services import ensure_default_categories
from apps.recordings.models import Playlist, Recital, Recording


PUBLIC_ROUTES = [
    "/",
    "/search/",
    "/charts/",
    "/recitals/",
    "/playlists/",
    "/catalog/sample-sets/",
    "/catalog/composers/",
    "/forum/",
    "/accounts/login/",
    "/accounts/register/",
]

AUTH_GATED_ROUTES = [
    "/upload/",
    "/interactions/notifications/",
    "/interactions/messages/",
]

MOD_ROUTES = [
    "/core/moderation/",
]

STAFF_ROUTES = [
    "/core/audit-log/",
    "/admin/",
]


@pytest.mark.django_db
def test_smoke_anonymous_routes(client, site_config):
    """Anonymous users get 200 on public pages and 302 redirects on auth-gated pages (zero 500s)."""
    for url in PUBLIC_ROUTES:
        resp = client.get(url)
        assert resp.status_code == 200, f"GET {url} as anon returned {resp.status_code}"

    for url in AUTH_GATED_ROUTES + MOD_ROUTES + STAFF_ROUTES:
        resp = client.get(url)
        assert resp.status_code == 302, f"GET {url} as anon expected 302, got {resp.status_code}"


@pytest.mark.django_db
def test_smoke_authenticated_regular_user_routes(client, user_factory, site_config):
    """Regular logged-in user gets 200 on public + member pages and 403/302 on mod/staff/admin pages."""
    member = user_factory(username="smoke_member", trust_level=1)
    client.force_login(member)

    for url in [
        "/",
        "/search/",
        "/charts/",
        "/upload/",
        "/recitals/",
        "/playlists/",
        "/catalog/sample-sets/",
        "/catalog/composers/",
        "/forum/",
        "/interactions/notifications/",
        "/interactions/messages/",
        f"/accounts/u/{member.username}/",
        "/accounts/settings/profile/",
    ]:
        resp = client.get(url)
        assert resp.status_code == 200, f"GET {url} as member returned {resp.status_code}"

    # Login/register redirect when already signed in
    assert client.get("/accounts/login/").status_code == 302
    assert client.get("/accounts/register/").status_code == 302

    # Mod & staff pages reject non-privileged users cleanly (403, not 500)
    assert client.get("/core/moderation/").status_code == 403
    assert client.get("/core/audit-log/").status_code == 403
    # Django admin redirects non-staff to admin login
    assert client.get("/admin/").status_code == 302


@pytest.mark.django_db
def test_smoke_moderator_and_admin_routes(client, user_factory, site_config):
    """Moderator accesses /core/moderation/ (200); Superuser accesses /core/audit-log/ and /admin/ (200)."""
    mod = user_factory(username="smoke_mod", role=User.ROLE_MODERATOR, trust_level=2)
    client.force_login(mod)
    assert client.get("/core/moderation/").status_code == 200

    admin_user = user_factory(
        username="smoke_admin",
        role=User.ROLE_ADMIN,
        is_staff=True,
        is_superuser=True,
        trust_level=2,
    )
    client.force_login(admin_user)
    for url in MOD_ROUTES + STAFF_ROUTES:
        resp = client.get(url)
        assert resp.status_code == 200, f"GET {url} as admin returned {resp.status_code}"


@pytest.mark.django_db
def test_smoke_detail_pages_with_populated_objects(client, user_factory, site_config):
    """Render detail views for Recording, SampleSet, ForumTopic, Recital, and Playlist without errors."""
    user = user_factory(username="detail_smoke_user", trust_level=1)
    composer = Composer.objects.create(name="César Franck")
    ss = SampleSet.objects.create(
        name="Sainte-Clotilde Paris",
        producer="Sonus Paradisi",
        organ_builder="Aristide Cavaillé-Coll",
        created_by=user,
    )
    rec = Recording.objects.create(
        uploader=user,
        title="Choral No. 3 in A Minor",
        composer=composer,
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec.sample_sets.add(ss)
    cats = ensure_default_categories()
    topic = ForumTopic.objects.create(
        category=cats["concert-hall-discussions"],
        title=rec.title,
        author=user,
        recording=rec,
    )
    recital = Recital.objects.create(curator=user, title="Franck Three Chorals", is_public=True)
    playlist = Playlist.objects.create(owner=user, title="French Symphonic", is_public=True)

    client.force_login(user)
    for url in [
        rec.get_absolute_url(),
        ss.get_absolute_url(),
        topic.get_absolute_url(),
        recital.get_absolute_url(),
        playlist.get_absolute_url(),
    ]:
        resp = client.get(url)
        assert resp.status_code == 200, f"GET {url} returned {resp.status_code}"


@pytest.mark.django_db
def test_populated_profile_and_all_new_pages_render_without_template_errors(
    client, user_factory, site_config
):
    """Populated profile (playlists, recordings, owned sample sets, supporter badge) and
    all newer routes render cleanly with zero VariableDoesNotExist / 500 errors."""
    from apps.forum.models import ForumPost
    from apps.interactions.models import DirectMessage, Notification, Reaction, ReactionType
    from apps.recordings.models import PlayEvent, PlaylistItem, RecitalItem
    from apps.sponsorships.models import SupporterTier, UserSponsorship
    from apps.sponsorships.services import sync_user_supporter_benefits

    organist = user_factory(
        username="populated_organist",
        role=User.ROLE_SAMPLE_PRODUCER,
        trust_level=1,
        profile_public_to_logged_in=True,
        profile_public_to_guests=True,
    )
    viewer = user_factory(username="populated_viewer", trust_level=1)
    admin = user_factory(
        username="populated_admin",
        role=User.ROLE_ADMIN,
        is_staff=True,
        is_superuser=True,
        trust_level=2,
    )

    composer = Composer.objects.create(name="Louis Vierne")
    ss = SampleSet.objects.create(
        name="Notre-Dame de Paris",
        producer="Demo Producer",
        organ_builder="Aristide Cavaillé-Coll",
        created_by=organist,
    )
    ss.owners.add(organist)

    rec = Recording.objects.create(
        uploader=organist,
        title="Carillon de Westminster",
        composer=composer,
        composer_freetext="L. Vierne",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec.sample_sets.add(ss)
    PlayEvent.objects.create(recording=rec, user=viewer, ip_hash="smoke-hash-1")

    rt, _ = ReactionType.objects.get_or_create(
        code="plus_one", defaults={"label": "+1", "emoji": "👍"}
    )
    Reaction.objects.create(
        user=viewer,
        reaction_type=rt,
        target_type=Reaction.TARGET_RECORDING,
        target_id=str(rec.pk),
    )

    recital = Recital.objects.create(curator=organist, title="Vierne Evening", is_public=True)
    RecitalItem.objects.create(recital=recital, recording=rec, position=1)

    playlist = Playlist.objects.create(
        owner=organist,
        title="Cathedral Acoustics Favorites",
        description="Big French symphonic acoustics.",
        is_public=True,
    )
    PlaylistItem.objects.create(playlist=playlist, recording=rec, position=1)

    cats = ensure_default_categories()
    topic = ForumTopic.objects.create(
        category=cats["concert-hall-discussions"],
        title=rec.title,
        author=organist,
        recording=rec,
    )
    ForumPost.objects.create(topic=topic, author=viewer, body_markdown="Magnificent reeds!")

    DirectMessage.objects.create(
        sender=viewer,
        recipient=organist,
        subject="Great registration",
        body_markdown="Loved the 32-foot Bombarde!",
    )
    Notification.objects.create(
        recipient=organist,
        actor=viewer,
        kind=Notification.KIND_REACTION,
        title="New reaction",
        link_url=rec.get_absolute_url(),
    )

    tier = SupporterTier.objects.create(
        name="Smoke Principal 8'",
        slug="smoke-principal-8",
        badge_label="Principal 8' Supporter",
        min_monthly_cents=500,
        bonus_storage_gb=10,
    )
    UserSponsorship.objects.create(
        user=organist,
        tier=tier,
        provider="manual",
        status=UserSponsorship.STATUS_ACTIVE,
        amount_cents=500,
    )
    sync_user_supporter_benefits(organist)

    # 1. Guest viewing populated public profile (catches playlist.name bug!) & support page
    for url in [f"/accounts/u/{organist.username}/", "/support/"]:
        resp = client.get(url)
        assert resp.status_code == 200, f"Guest GET {url} returned {resp.status_code}"
    assert "Cathedral Acoustics Favorites" in client.get(f"/accounts/u/{organist.username}/").content.decode()

    # 2. Organist (sample_producer) viewing own populated profile, settings, stats, messages, import
    client.force_login(organist)
    for url in [
        f"/accounts/u/{organist.username}/",
        "/accounts/settings/profile/",
        "/accounts/settings/security/",
        "/support/",
        "/stats/",
        "/stats/my-music/",
        "/stats/sample-sets/",
        f"/stats/recording/{rec.pk}/",
        f"/stats/sample-set/{ss.slug}/",
        "/import/",
        "/interactions/notifications/",
        "/interactions/messages/",
        f"/interactions/messages/with/{viewer.username}/",
        rec.get_absolute_url(),
        ss.get_absolute_url(),
        topic.get_absolute_url(),
        recital.get_absolute_url(),
        playlist.get_absolute_url(),
    ]:
        resp = client.get(url)
        assert resp.status_code == 200, f"Organist GET {url} returned {resp.status_code}"

    # 3. Admin viewing global stats, free-text curation, moderation queue, and audit log
    client.force_login(admin)
    for url in [
        "/stats/global/",
        "/catalog/curation/freetext/",
        "/core/moderation/",
        "/core/audit-log/",
        "/admin/",
    ]:
        resp = client.get(url)
        assert resp.status_code == 200, f"Admin GET {url} returned {resp.status_code}"


def test_templates_have_no_multiline_hash_comments_and_logging_handlers_configured():
    """Guard against multi-line {# ... #} template comments and verify rotating file logging."""
    import logging
    import pathlib
    import re
    from django.conf import settings

    templates_dir = pathlib.Path(settings.BASE_DIR) / "templates"
    multiline_hits: list[str] = []
    for tpl in sorted(templates_dir.rglob("*.html")):
        text = tpl.read_text(encoding="utf-8")
        for match in re.finditer(r"\{#", text):
            line_end = text.find("\n", match.start())
            close = text.find("#}", match.start())
            if close == -1 or (line_end != -1 and close > line_end):
                lineno = text[: match.start()].count("\n") + 1
                multiline_hits.append(f"{tpl.relative_to(settings.BASE_DIR)}:{lineno}")

    assert not multiline_hits, f"Multi-line {{# #}} comments found (use {{% comment %}}): {multiline_hits}"

    # Verify persistent rotating log handlers are configured and log directory exists
    assert settings.LOG_DIR.exists()
    handlers = settings.LOGGING["handlers"]
    if settings.LOG_TO_FILES:
        assert "app_file" in handlers
        assert "error_file" in handlers
        assert "worker_file" in handlers
        # Emit a test log line and confirm app.log exists on disk
        logging.getLogger("apps.core").info("Smoke test log check")
        assert (settings.LOG_DIR / "app.log").exists()
