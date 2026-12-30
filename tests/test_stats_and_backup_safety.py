"""Comprehensive tests for Music/Sample Set/Global Statistics & Timelines and
Database Backup Production Safety checks.
"""
from __future__ import annotations

import html as html_lib
import io
import json
import re
import secrets
from datetime import date, timedelta

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import SampleSet
from apps.forum.models import ForumCategory, ForumPost, ForumTopic
from apps.interactions.models import Reaction, ReactionType
from apps.recordings.models import PlayEvent, Recording

_CHART_SCRIPT_RE = re.compile(
    r'<script id="vpo-stats-chart-payload" type="application/json">(.*?)</script>',
    re.DOTALL,
)


def _extract_chart_payload(resp) -> dict:
    """Parse the embedded JSON timeline payload from rendered stats dashboard HTML."""
    html = resp.content.decode("utf-8")
    match = _CHART_SCRIPT_RE.search(html)
    assert match is not None, "Expected <script id='vpo-stats-chart-payload'> JSON in stats HTML"
    payload = json.loads(match.group(1))
    assert payload == resp.context["chart_payload"]
    return payload


def _assert_consecutive_daily_buckets(buckets: list[dict], expected_days: int) -> None:
    assert len(buckets) == expected_days
    parsed = [date.fromisoformat(b["bucket"]) for b in buckets]
    for prev, curr in zip(parsed, parsed[1:]):
        assert curr - prev == timedelta(days=1)


def _assert_consecutive_monthly_buckets(buckets: list[dict]) -> None:
    assert len(buckets) >= 1
    ym_list = [tuple(int(part) for part in b["bucket"].split("-")) for b in buckets]
    for (y1, m1), (y2, m2) in zip(ym_list, ym_list[1:]):
        assert (y2 * 12 + (m2 - 1)) - (y1 * 12 + (m1 - 1)) == 1


def _make_reaction_types() -> tuple[ReactionType, ReactionType]:
    bravo, _ = ReactionType.objects.get_or_create(
        code="bravo",
        defaults={"label": "Bravo", "emoji": "👏", "sort_order": 1, "is_active": True},
    )
    insp, _ = ReactionType.objects.get_or_create(
        code="inspiring",
        defaults={"label": "Inspiring", "emoji": "✨", "sort_order": 2, "is_active": True},
    )
    return bravo, insp


def _base_hardened_prod_settings(tmp_path) -> dict:
    """Return a clean baseline of hardened production settings (minus backup overrides)."""
    known_hosts = tmp_path / "storagebox_known_hosts"
    known_hosts.write_text(
        "[u12345.your-storagebox.de]:23 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA\n",
        encoding="utf-8",
    )
    return dict(
        DEBUG=False,
        SECRET_KEY=secrets.token_urlsafe(52),
        ALTCHA_HMAC_KEY=secrets.token_urlsafe(40),
        CAPTCHA_BACKEND="altcha",
        ALLOWED_HOSTS=["organ.example.org"],
        CSRF_TRUSTED_ORIGINS=["https://organ.example.org"],
        SESSION_COOKIE_SECURE=True,
        CSRF_COOKIE_SECURE=True,
        LANGUAGE_COOKIE_SECURE=True,
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
        SECURE_HSTS_SECONDS=31536000,
        X_FRAME_OPTIONS="DENY",
        TRUSTED_PROXY_COUNT=1,
        STORAGE_BACKEND="s3",
        S3_BUCKET_NAME="vpo-prod-media",
        S3_ACCESS_KEY_ID="AKIAEXAMPLEKEY1234",
        S3_SECRET_ACCESS_KEY="prod-s3-secret-key-value-987654321",
        S3_PUBLIC_BASE_URL="https://media.organ.example.org",
        COLD_ARCHIVE_BACKEND="sftp",
        COLD_SFTP_HOST="u12345.your-storagebox.de",
        COLD_SFTP_USERNAME="u12345",
        COLD_SFTP_KNOWN_HOSTS_PATH=str(known_hosts),
        COLD_SFTP_INSECURE_AUTO_ADD_HOST_KEYS=False,
        DB_BACKUP_TARGET="",
        RESTIC_REPOSITORY="",
        BORG_REPO="",
        DB_BACKUP_HEARTBEAT_PATH=str(tmp_path / "missing_heartbeat.json"),
        DB_BACKUP_MAX_AGE_HOURS=36,
        DB_BACKUP_APPEND_ONLY=True,
        IMPORT_API_ALLOWED_ORIGINS=[],
        EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
        EMAIL_HOST="smtp.organ.example.org",
        WEBAUTHN_RP_ID="organ.example.org",
        WEBAUTHN_ORIGIN="https://organ.example.org",
        OAUTH_GOOGLE_CLIENT_ID="",
        OAUTH_GOOGLE_CLIENT_SECRET="",
        OAUTH_GITHUB_CLIENT_ID="",
        OAUTH_GITHUB_CLIENT_SECRET="",
        OAUTH_OIDC_CLIENT_ID="",
        OAUTH_OIDC_CLIENT_SECRET="",
        OAUTH_OIDC_AUTH_URL="",
        OAUTH_OIDC_TOKEN_URL="",
        OAUTH_OIDC_USERINFO_URL="",
    )


def _run_safety_check(settings_dict: dict) -> tuple[int, dict]:
    """Run ``check_production_safety --json`` and return ``(exit_code, parsed_report)``."""
    out = io.StringIO()
    exit_code = 0
    with override_settings(**settings_dict):
        try:
            call_command("check_production_safety", "--json", stdout=out)
        except SystemExit as exc:
            exit_code = int(exc.code) if exc.code is not None else 0
    return exit_code, json.loads(out.getvalue())


# =============================================================================
# 1. Per-User Music Stats & Timelines
# =============================================================================


@pytest.mark.django_db
def test_stats_endpoints_redirect_anonymous_guest_to_login(client, user_factory, site_config):
    owner = user_factory(username="anon_check_owner", role=User.ROLE_USER)
    rec = Recording.objects.create(
        uploader=owner,
        title="Guest Blocked Prelude",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    ss = SampleSet.objects.create(
        name="Guest Blocked Organ",
        producer="Baroque Samples",
        created_by=owner,
    )

    for url in [
        "/stats/",
        "/stats/my-music/",
        "/stats/sample-sets/",
        "/stats/global/",
        f"/stats/recording/{rec.pk}/",
        f"/stats/sample-set/{ss.slug}/",
    ]:
        resp = client.get(url)
        assert resp.status_code == 302, f"Expected redirect for anonymous guest on {url}"
        assert "/accounts/login/" in resp["Location"]


@pytest.mark.django_db
def test_user_music_stats_timelines_breakdown_history_privacy_and_isolation(
    client, user_factory, site_config
):
    now = timezone.now()
    alice = user_factory(username="alice_organist", role=User.ROLE_USER)
    bob = user_factory(username="bob_organist", role=User.ROLE_USER)
    listener = user_factory(username="concert_listener", role=User.ROLE_USER)

    bravo, inspiring = _make_reaction_types()
    cat = ForumCategory.objects.create(
        name="Concert Hall Stats Test",
        slug="concert-hall-stats-test",
        is_recording_category=True,
    )

    rec_alice = Recording.objects.create(
        uploader=alice,
        title="Passacaglia BWV 582",
        status=Recording.STATUS_PUBLISHED,
        published_at=now - timedelta(days=450),
    )
    rec_bob = Recording.objects.create(
        uploader=bob,
        title="Bob Private Symphonie",
        status=Recording.STATUS_PUBLISHED,
        published_at=now - timedelta(days=2),
    )

    secret_ip_hash_1 = "deadbeef_raw_ip_hash_should_never_leak_1111"
    secret_ip_hash_2 = "cafebabe_raw_ip_hash_should_never_leak_2222"
    secret_session_key = "super_secret_session_key_99999"

    # Plays across different time windows: 2 days ago (in 7d), 15 days ago (in 30d),
    # 60 days ago (in 90d), 200 days ago (in 365d), 430 days ago (only in all).
    play_offsets_days = [2, 15, 60, 200, 430]
    for idx, days_ago in enumerate(play_offsets_days):
        ev = PlayEvent.objects.create(
            recording=rec_alice,
            user=listener if idx % 2 == 0 else None,
            ip_hash=secret_ip_hash_1 if idx == 0 else f"{secret_ip_hash_2}_{idx}",
            session_key=secret_session_key,
        )
        PlayEvent.objects.filter(pk=ev.pk).update(created_at=now - timedelta(days=days_ago))

    # Bob's play should NOT appear in Alice's stats
    bob_play = PlayEvent.objects.create(
        recording=rec_bob,
        user=listener,
        ip_hash="bob_secret_ip_hash_0000",
        session_key="bob_secret_session",
    )
    PlayEvent.objects.filter(pk=bob_play.pk).update(created_at=now - timedelta(days=1))

    # Reactions on Alice's recording (2 recent, 1 old > 30d)
    rx1 = Reaction.objects.create(
        user=listener,
        reaction_type=bravo,
        target_type=Reaction.TARGET_RECORDING,
        target_id=str(rec_alice.pk),
    )
    Reaction.objects.filter(pk=rx1.pk).update(created_at=now - timedelta(days=1))

    rx2 = Reaction.objects.create(
        user=bob,
        reaction_type=bravo,
        target_type=Reaction.TARGET_RECORDING,
        target_id=str(rec_alice.pk),
    )
    Reaction.objects.filter(pk=rx2.pk).update(created_at=now - timedelta(days=40))

    rx3 = Reaction.objects.create(
        user=listener,
        reaction_type=inspiring,
        target_type=Reaction.TARGET_RECORDING,
        target_id=str(rec_alice.pk),
    )
    Reaction.objects.filter(pk=rx3.pk).update(created_at=now - timedelta(days=3))

    # Comments on Alice's recording (1 recent, 1 old > 30d, 1 pending mod excluded)
    topic = ForumTopic.objects.create(
        category=cat,
        title=rec_alice.title,
        author=alice,
        recording=rec_alice,
    )
    post_recent = ForumPost.objects.create(
        topic=topic,
        author=listener,
        body_markdown="Sublime pedal registration in the variations!",
    )
    ForumPost.objects.filter(pk=post_recent.pk).update(created_at=now - timedelta(days=1))

    post_old = ForumPost.objects.create(
        topic=topic,
        author=bob,
        body_markdown="Loved the plenum registration.",
    )
    ForumPost.objects.filter(pk=post_old.pk).update(created_at=now - timedelta(days=50))

    ForumPost.objects.create(
        topic=topic,
        author=bob,
        body_markdown="Pending moderation post should be excluded",
        is_pending_mod=True,
    )

    client.force_login(alice)

    # /stats/ renders the user's music stats overview
    overview_resp = client.get("/stats/")
    assert overview_resp.status_code == 200
    assert overview_resp.context["active_tab"] == "my_music"
    assert overview_resp.context["kpis"]["recording_count"] == 1

    # Check all 5 time ranges: 7d, 30d, 90d, 365d, all
    expected_specs = {
        "7d": ("day", 7, 1, 2, 1),
        "30d": ("day", 30, 2, 2, 1),
        "90d": ("day", 90, 3, 3, 2),
        "365d": ("month", 12, 4, 3, 2),
        "all": ("month", None, 5, 3, 2),
    }

    for range_key, (exp_gran, exp_len, exp_plays, exp_rx, exp_comments) in expected_specs.items():
        resp = client.get(f"/stats/my-music/?range={range_key}")
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")

        # Privacy: raw ip_hash and session_key MUST NEVER appear in rendered HTML
        assert secret_ip_hash_1 not in html
        assert secret_ip_hash_2 not in html
        assert secret_session_key not in html

        # Isolation: Bob's recording is not shown in Alice's personal breakdown
        assert rec_alice.title in html
        assert rec_bob.title not in html

        kpis = resp.context["kpis"]
        assert kpis["recording_count"] == 1
        assert kpis["plays_in_range"] == exp_plays
        assert kpis["plays_all_time"] == 5
        assert kpis["reactions_in_range"] == exp_rx
        assert kpis["reactions_all_time"] == 3
        assert kpis["comments_in_range"] == exp_comments
        assert kpis["comments_all_time"] == 2

        # Validate embedded continuous zero-filled timeline JSON
        payload = _extract_chart_payload(resp)
        assert payload["granularity"] == exp_gran
        buckets = payload["buckets"]
        if exp_gran == "day":
            _assert_consecutive_daily_buckets(buckets, exp_len)
        else:
            _assert_consecutive_monthly_buckets(buckets)
            if exp_len is not None:
                assert len(buckets) == exp_len
            else:
                # 430 days ago spans at least 14 consecutive months to today
                assert len(buckets) >= 14

        # Zero-filled check: there are zero-value buckets as well as matching totals
        assert any(
            b["plays"] == 0 and b["reactions"] == 0 and b["comments"] == 0
            for b in buckets
        )
        assert sum(b["plays"] for b in buckets) == exp_plays
        assert sum(b["reactions"] for b in buckets) == exp_rx
        assert sum(b["comments"] for b in buckets) == exp_comments

    # Check ReactionType breakdown & recent history on 30d view
    resp_30d = client.get("/stats/my-music/?range=30d")
    html_30d = resp_30d.content.decode("utf-8")
    rx_by_code = {row["code"]: row for row in resp_30d.context["reaction_breakdown"]}
    assert rx_by_code["bravo"]["count_in_range"] == 1
    assert rx_by_code["bravo"]["count_all_time"] == 2
    assert rx_by_code["inspiring"]["count_in_range"] == 1
    assert rx_by_code["inspiring"]["count_all_time"] == 1

    history = resp_30d.context["recent_history"]
    kinds = {ev["kind"] for ev in history}
    assert {"play", "reaction", "comment"} <= kinds
    assert "Sublime pedal registration" in html_30d
    assert "Pending moderation post" not in html_30d

    # Per-recording detail: Alice gets 200 for her own recording, 403 for Bob's recording
    own_detail = client.get(f"/stats/recording/{rec_alice.pk}/?range=all")
    assert own_detail.status_code == 200
    assert own_detail.context["kpis"]["plays_all_time"] == 5
    own_html = own_detail.content.decode("utf-8")
    assert secret_ip_hash_1 not in own_html
    assert secret_ip_hash_2 not in own_html
    assert secret_session_key not in own_html

    other_detail = client.get(f"/stats/recording/{rec_bob.pk}/")
    assert other_detail.status_code == 403


# =============================================================================
# 2. Sample Set Provider Stats & Timelines
# =============================================================================


@pytest.mark.django_db
def test_sample_set_provider_stats_permissions_created_and_maintained_sets(
    client, user_factory, site_config
):
    now = timezone.now()
    plain_user = user_factory(username="ss_plain_user", role=User.ROLE_USER)
    producer_a = user_factory(username="ss_producer_a", role=User.ROLE_SAMPLE_PRODUCER)
    producer_b = user_factory(username="ss_producer_b", role=User.ROLE_SAMPLE_PRODUCER)
    owner_1 = user_factory(username="ss_owner_1", role=User.ROLE_USER)
    owner_2 = user_factory(username="ss_owner_2", role=User.ROLE_USER)
    owner_3 = user_factory(username="ss_owner_3", role=User.ROLE_USER)

    bravo, inspiring = _make_reaction_types()

    # Sample set created by Producer A
    ss_created = SampleSet.objects.create(
        name="Silbermann Dresden",
        producer="Producer A Samples",
        created_by=producer_a,
    )
    ss_created.owners.add(owner_1, owner_2)

    # Sample set created by Producer B, where Producer A is in `maintainers`
    ss_maintained = SampleSet.objects.create(
        name="Cavaille-Coll Rouen",
        producer="Shared Samples",
        created_by=producer_b,
    )
    ss_maintained.maintainers.add(producer_a)
    ss_maintained.owners.add(owner_2, owner_3)  # owner_2 shared across both sets

    # Sample set owned solely by Producer B (Producer A is neither created_by nor maintainer)
    ss_other = SampleSet.objects.create(
        name="Schnitger Hamburg Exclusive",
        producer="Producer B Exclusive",
        created_by=producer_b,
    )
    ss_other.owners.add(owner_1)

    # Linked published recordings
    rec_1 = Recording.objects.create(
        uploader=owner_1,
        title="Fugue on Dresden",
        status=Recording.STATUS_PUBLISHED,
        published_at=now - timedelta(days=3),
    )
    rec_1.sample_sets.add(ss_created)

    rec_2 = Recording.objects.create(
        uploader=owner_2,
        title="Final on Rouen",
        status=Recording.STATUS_PUBLISHED,
        published_at=now - timedelta(days=45),
    )
    rec_2.sample_sets.add(ss_maintained)

    rec_other = Recording.objects.create(
        uploader=owner_3,
        title="Hamburg Toccata",
        status=Recording.STATUS_PUBLISHED,
        published_at=now - timedelta(days=1),
    )
    rec_other.sample_sets.add(ss_other)

    # Plays on linked recordings
    p1 = PlayEvent.objects.create(
        recording=rec_1,
        user=owner_2,
        ip_hash="ss_secret_ip_hash_dresden",
    )
    PlayEvent.objects.filter(pk=p1.pk).update(created_at=now - timedelta(days=2))

    p2 = PlayEvent.objects.create(
        recording=rec_1,
        user=None,
        ip_hash="ss_secret_ip_hash_dresden_guest",
    )
    PlayEvent.objects.filter(pk=p2.pk).update(created_at=now - timedelta(days=1))

    p3 = PlayEvent.objects.create(
        recording=rec_2,
        user=owner_1,
        ip_hash="ss_secret_ip_hash_rouen",
    )
    PlayEvent.objects.filter(pk=p3.pk).update(created_at=now - timedelta(days=5))

    p_other = PlayEvent.objects.create(
        recording=rec_other,
        user=owner_1,
        ip_hash="ss_secret_ip_hash_other",
    )
    PlayEvent.objects.filter(pk=p_other.pk).update(created_at=now - timedelta(days=1))

    # Reactions on sample sets and linked recordings
    rx_ss = Reaction.objects.create(
        user=owner_1,
        reaction_type=bravo,
        target_type=Reaction.TARGET_SAMPLE_SET,
        target_id=str(ss_created.pk),
    )
    Reaction.objects.filter(pk=rx_ss.pk).update(created_at=now - timedelta(days=2))

    rx_ss_m = Reaction.objects.create(
        user=owner_3,
        reaction_type=inspiring,
        target_type=Reaction.TARGET_SAMPLE_SET,
        target_id=str(ss_maintained.pk),
    )
    Reaction.objects.filter(pk=rx_ss_m.pk).update(created_at=now - timedelta(days=4))

    rx_rec = Reaction.objects.create(
        user=owner_3,
        reaction_type=bravo,
        target_type=Reaction.TARGET_RECORDING,
        target_id=str(rec_1.pk),
    )
    Reaction.objects.filter(pk=rx_rec.pk).update(created_at=now - timedelta(days=1))

    # 1. Plain ROLE_USER gets 403 on /stats/sample-sets/ and /stats/sample-set/<slug>/
    client.force_login(plain_user)
    assert client.get("/stats/sample-sets/").status_code == 403
    assert client.get(f"/stats/sample-set/{ss_created.slug}/").status_code == 403
    assert client.get(f"/stats/sample-set/{ss_maintained.slug}/").status_code == 403

    # 2. ROLE_SAMPLE_PRODUCER sees stats for created_by AND maintainers sets, but NOT ss_other
    client.force_login(producer_a)
    resp = client.get("/stats/sample-sets/?range=30d")
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "ss_secret_ip_hash_dresden" not in html
    assert "ss_secret_ip_hash_rouen" not in html

    kpis = resp.context["kpis"]
    assert kpis["sample_set_count"] == 2
    assert kpis["linked_recordings_all_time"] == 2
    assert kpis["linked_recordings_in_range"] == 1  # rec_1 published 3d ago; rec_2 was 45d ago
    assert kpis["plays_in_range"] == 3  # 2 on rec_1 + 1 on rec_2
    assert kpis["plays_all_time"] == 3
    assert kpis["sample_set_reactions_in_range"] == 2
    assert kpis["recording_reactions_in_range"] == 1
    assert kpis["total_owners"] == 3  # distinct owners across both sets: owner_1, owner_2, owner_3

    items_by_slug = {item["slug"]: item for item in resp.context["sample_set_items"]}
    assert set(items_by_slug.keys()) == {ss_created.slug, ss_maintained.slug}
    assert ss_other.slug not in items_by_slug
    assert items_by_slug[ss_created.slug]["owner_count"] == 2
    assert items_by_slug[ss_created.slug]["recording_count"] == 1
    assert items_by_slug[ss_created.slug]["plays_in_range"] == 2
    assert items_by_slug[ss_created.slug]["reactions_in_range"] == 1
    assert items_by_slug[ss_maintained.slug]["owner_count"] == 2
    assert items_by_slug[ss_maintained.slug]["recording_count"] == 1
    assert items_by_slug[ss_maintained.slug]["plays_in_range"] == 1
    assert items_by_slug[ss_maintained.slug]["reactions_in_range"] == 1

    # Continuous zero-filled timeline for sample set plays/reactions/new_recordings
    payload = _extract_chart_payload(resp)
    assert payload["granularity"] == "day"
    _assert_consecutive_daily_buckets(payload["buckets"], 30)
    assert sum(b["plays"] for b in payload["buckets"]) == 3
    assert sum(b["new_recordings"] for b in payload["buckets"]) == 1
    assert sum(b["reactions"] for b in payload["buckets"]) == 3  # 2 set rx + 1 rec rx

    # 3. Producer A gets 200 on detail pages for created_by & maintained sets, 403 on other producer's set
    detail_created = client.get(f"/stats/sample-set/{ss_created.slug}/?range=30d")
    assert detail_created.status_code == 200
    assert detail_created.context["kpis"]["plays_in_range"] == 2
    assert detail_created.context["kpis"]["total_owners"] == 2
    assert detail_created.context["kpis"]["linked_recordings_all_time"] == 1

    detail_maintained = client.get(f"/stats/sample-set/{ss_maintained.slug}/?range=90d")
    assert detail_maintained.status_code == 200
    assert detail_maintained.context["kpis"]["plays_in_range"] == 1
    assert detail_maintained.context["kpis"]["linked_recordings_in_range"] == 1
    assert detail_maintained.context["kpis"]["total_owners"] == 2

    assert client.get(f"/stats/sample-set/{ss_other.slug}/").status_code == 403


# =============================================================================
# 3. Statistics Visibility Role (ROLE_STATS_VIEWER), can_view_all_stats, Mods & Admins
# =============================================================================


@pytest.mark.django_db
def test_stats_visibility_roles_and_flag_access_control(client, user_factory, site_config):
    now = timezone.now()
    regular_user = user_factory(username="vis_regular", role=User.ROLE_USER, can_view_all_stats=False)
    producer_user = user_factory(
        username="vis_producer", role=User.ROLE_SAMPLE_PRODUCER, can_view_all_stats=False
    )
    stats_viewer = user_factory(username="vis_stats_viewer", role=User.ROLE_STATS_VIEWER)
    flagged_user = user_factory(
        username="vis_flagged_user", role=User.ROLE_USER, can_view_all_stats=True
    )
    moderator = user_factory(username="vis_moderator", role=User.ROLE_MODERATOR)
    admin = user_factory(username="vis_admin", role=User.ROLE_ADMIN)

    other_owner = user_factory(username="vis_other_owner", role=User.ROLE_USER)
    other_producer = user_factory(username="vis_other_producer", role=User.ROLE_SAMPLE_PRODUCER)

    ss = SampleSet.objects.create(
        name="Zwollse Schnitger",
        producer="Other Organ Co",
        created_by=other_producer,
    )
    ss.owners.add(other_owner)

    rec = Recording.objects.create(
        uploader=other_owner,
        title="Toccata & Fugue in D Minor",
        status=Recording.STATUS_PUBLISHED,
        published_at=now - timedelta(days=2),
    )
    rec.sample_sets.add(ss)
    PlayEvent.objects.create(
        recording=rec,
        user=regular_user,
        ip_hash="global_secret_ip_hash_never_expose",
    )

    global_url = reverse("recordings:stats_global")
    rec_stats_url = reverse("recordings:stats_recording_detail", kwargs={"pk": rec.pk})
    ss_stats_url = reverse("recordings:stats_sample_set_detail", kwargs={"slug": ss.slug})

    # Regular user and producer without can_view_all_stats get 403 on /stats/global/
    for unauthorized in (regular_user, producer_user):
        client.force_login(unauthorized)
        assert client.get(global_url).status_code == 403
        assert client.get(rec_stats_url).status_code == 403
        assert client.get(ss_stats_url).status_code == 403

    # ROLE_STATS_VIEWER, can_view_all_stats=True, ROLE_MODERATOR, ROLE_ADMIN all get 200 everywhere
    for authorized in (stats_viewer, flagged_user, moderator, admin):
        client.force_login(authorized)

        g_resp = client.get(f"{global_url}?range=30d")
        assert g_resp.status_code == 200, f"Expected 200 on /stats/global/ for {authorized.username}"
        g_html = g_resp.content.decode("utf-8")
        assert "global_secret_ip_hash_never_expose" not in g_html
        assert html_lib.escape(rec.title) in g_html
        assert html_lib.escape(ss.name) in g_html
        assert g_resp.context["kpis"]["recording_count"] == 1
        assert g_resp.context["kpis"]["plays_in_range"] == 1
        assert g_resp.context["kpis"]["sample_set_count"] == 1
        assert g_resp.context["kpis"]["total_owners"] == 1
        payload = _extract_chart_payload(g_resp)
        _assert_consecutive_daily_buckets(payload["buckets"], 30)

        r_resp = client.get(rec_stats_url)
        assert r_resp.status_code == 200, (
            f"Expected 200 on other user's recording stats for {authorized.username}"
        )
        assert r_resp.context["kpis"]["plays_in_range"] == 1

        s_resp = client.get(ss_stats_url)
        assert s_resp.status_code == 200, (
            f"Expected 200 on other producer's sample set stats for {authorized.username}"
        )
        assert s_resp.context["kpis"]["plays_in_range"] == 1

        ss_list_resp = client.get("/stats/sample-sets/?scope=all")
        assert ss_list_resp.status_code == 200
        assert ss.name in ss_list_resp.content.decode("utf-8")


# =============================================================================
# 4. Database Backup Production Safety Checks (check_production_safety)
# =============================================================================


@pytest.mark.django_db
def test_check_production_safety_db_backup_checks(tmp_path):
    base = _base_hardened_prod_settings(tmp_path)
    valid_target = "ssh://u12345-sub1@u12345-sub1.your-storagebox.de:23/./borg-repo"

    # 1. DEBUG=False with empty DB_BACKUP_TARGET -> db_backup_configured is FAIL
    code_empty, rep_empty = _run_safety_check({**base, "DB_BACKUP_TARGET": ""})
    checks_empty = {c["id"]: c for c in rep_empty["checks"]}
    assert code_empty == 1
    assert rep_empty["ok"] is False
    assert checks_empty["db_backup_configured"]["status"] == "FAIL"

    # 2. DEBUG=False with placeholder DB_BACKUP_TARGET="sftp:uXXXXXX@..." -> FAIL
    code_ph, rep_ph = _run_safety_check(
        {
            **base,
            "DB_BACKUP_TARGET": "sftp:uXXXXXX@uXXXXXX.your-storagebox.de:23/./restic-repo",
        }
    )
    checks_ph = {c["id"]: c for c in rep_ph["checks"]}
    assert code_ph == 1
    assert rep_ph["ok"] is False
    assert checks_ph["db_backup_configured"]["status"] == "FAIL"

    # 3. DEBUG=False with valid DB_BACKUP_TARGET and missing heartbeat file -> WARN (0 FAILs)
    missing_hb = tmp_path / "does_not_exist_heartbeat.json"
    code_missing, rep_missing = _run_safety_check(
        {
            **base,
            "DB_BACKUP_TARGET": valid_target,
            "DB_BACKUP_HEARTBEAT_PATH": str(missing_hb),
        }
    )
    checks_missing = {c["id"]: c for c in rep_missing["checks"]}
    assert code_missing == 0
    assert rep_missing["ok"] is True
    assert rep_missing["summary"]["fail"] == 0
    assert checks_missing["db_backup_configured"]["status"] == "WARN"

    # 4. DEBUG=False with valid DB_BACKUP_TARGET and fresh heartbeat JSON -> PASS
    fresh_hb = tmp_path / "fresh_heartbeat.json"
    fresh_hb.write_text(
        json.dumps(
            {
                "status": "ok",
                "timestamp_utc": timezone.now().isoformat(),
                "backup_tool": "borg",
            }
        ),
        encoding="utf-8",
    )
    code_fresh, rep_fresh = _run_safety_check(
        {
            **base,
            "DB_BACKUP_TARGET": valid_target,
            "DB_BACKUP_HEARTBEAT_PATH": str(fresh_hb),
            "DB_BACKUP_MAX_AGE_HOURS": 36,
            "DB_BACKUP_APPEND_ONLY": True,
        }
    )
    checks_fresh = {c["id"]: c for c in rep_fresh["checks"]}
    assert code_fresh == 0
    assert rep_fresh["ok"] is True
    assert rep_fresh["summary"]["fail"] == 0
    assert checks_fresh["db_backup_configured"]["status"] == "PASS"
    assert checks_fresh["db_backup_delete_isolation"]["status"] == "PASS"

    # 5. DEBUG=False with valid DB_BACKUP_TARGET and stale heartbeat JSON (48h old, max 36h) -> FAIL
    stale_hb = tmp_path / "stale_heartbeat.json"
    stale_hb.write_text(
        json.dumps(
            {
                "status": "ok",
                "timestamp_utc": (timezone.now() - timedelta(hours=48)).isoformat(),
                "backup_tool": "restic",
            }
        ),
        encoding="utf-8",
    )
    code_stale, rep_stale = _run_safety_check(
        {
            **base,
            "DB_BACKUP_TARGET": valid_target,
            "DB_BACKUP_HEARTBEAT_PATH": str(stale_hb),
            "DB_BACKUP_MAX_AGE_HOURS": 36,
        }
    )
    checks_stale = {c["id"]: c for c in rep_stale["checks"]}
    assert code_stale == 1
    assert rep_stale["ok"] is False
    assert checks_stale["db_backup_configured"]["status"] == "FAIL"

    # 6. DEBUG=False with valid DB_BACKUP_TARGET and corrupt heartbeat JSON -> FAIL
    corrupt_hb = tmp_path / "corrupt_heartbeat.json"
    corrupt_hb.write_text("{not-valid-json", encoding="utf-8")
    code_corrupt, rep_corrupt = _run_safety_check(
        {
            **base,
            "DB_BACKUP_TARGET": valid_target,
            "DB_BACKUP_HEARTBEAT_PATH": str(corrupt_hb),
        }
    )
    checks_corrupt = {c["id"]: c for c in rep_corrupt["checks"]}
    assert code_corrupt == 1
    assert rep_corrupt["ok"] is False
    assert checks_corrupt["db_backup_configured"]["status"] == "FAIL"

    # 7. DB_BACKUP_APPEND_ONLY=False -> db_backup_delete_isolation is WARN; True -> PASS
    code_no_ao, rep_no_ao = _run_safety_check(
        {
            **base,
            "DB_BACKUP_TARGET": valid_target,
            "DB_BACKUP_HEARTBEAT_PATH": str(fresh_hb),
            "DB_BACKUP_APPEND_ONLY": False,
        }
    )
    checks_no_ao = {c["id"]: c for c in rep_no_ao["checks"]}
    assert code_no_ao == 0
    assert checks_no_ao["db_backup_configured"]["status"] == "PASS"
    assert checks_no_ao["db_backup_delete_isolation"]["status"] == "WARN"
