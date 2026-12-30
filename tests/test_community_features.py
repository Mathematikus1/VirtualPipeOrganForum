"""Comprehensive integration tests for community, catalog, forum, search, moderation, and GDPR workflows."""
from __future__ import annotations

import base64
import json
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.accounts.models import User, UserBlock
from apps.accounts.services import delete_account_gdpr
from apps.catalog.models import Composer, SampleSet
from apps.core.antispam import (
    create_altcha_challenge,
    is_disposable_email,
    verify_altcha_payload,
)
from apps.core.markdown_utils import render_markdown, strip_external_links_if_tl0
from apps.core.models import AuditLog
from apps.core.moderation_service import restore_user_from_nuke, safe_spam_nuke
from apps.forum.models import ForumCategory, ForumPost, ForumTopic
from apps.forum.services import (
    build_post_tree,
    create_forum_post,
    ensure_default_categories,
)
from apps.interactions.models import DirectMessage, Notification, Reaction
from apps.interactions.services import send_direct_message
from apps.media_pipeline.models import MediaAsset
from apps.media_pipeline.storage import LocalColdArchive, LocalStorage
from apps.media_pipeline.worker import purge_expired_assets
from apps.recordings.models import Playlist, Recital, Recording
from apps.recordings.search import SearchService, rebuild_fts5_index
from tests.conftest import make_form_timing_token, solve_altcha_challenge


@pytest.mark.django_db
def test_antispam_altcha_honeypot_and_disposable_email(client, site_config):
    """Verify ALTCHA challenge + PoW verification, honeypot rejection, and disposable email blocking."""
    # 1. ALTCHA endpoint & verification
    resp = client.get("/core/altcha/challenge/")
    assert resp.status_code == 200
    challenge = resp.json()
    assert challenge["algorithm"] == "SHA-256"
    assert challenge["challenge"] and challenge["salt"] and challenge["signature"]

    valid_payload = solve_altcha_challenge(challenge)
    assert verify_altcha_payload(valid_payload) is True

    # Tampered number fails verification
    tampered = json.loads(base64.b64decode(valid_payload).decode("utf-8"))
    tampered["number"] = int(tampered["number"]) + 1
    tampered_b64 = base64.b64encode(json.dumps(tampered).encode("utf-8")).decode("ascii")
    assert verify_altcha_payload(tampered_b64) is False

    # Tampered signature fails verification
    bad_sig = json.loads(base64.b64decode(valid_payload).decode("utf-8"))
    bad_sig["signature"] = "0" * 64
    bad_sig_b64 = base64.b64encode(json.dumps(bad_sig).encode("utf-8")).decode("ascii")
    assert verify_altcha_payload(bad_sig_b64) is False

    # Direct helper check
    assert is_disposable_email("test@mailinator.com") is True
    assert is_disposable_email("organist@cathedral.org") is False

    # 2. Registration blocks filled honeypot
    hp_resp = client.post(
        "/accounts/register/",
        data={
            "username": "bot_honeypot",
            "email": "bot_hp@example.org",
            "password": "StrongOrganPassword!99",
            "password_confirm": "StrongOrganPassword!99",
            "website_url": "https://spam.invalid",
            "_form_token": make_form_timing_token(),
            "altcha": solve_altcha_challenge(),
        },
    )
    assert hp_resp.status_code == 200
    assert not User.objects.filter(username="bot_honeypot").exists()

    # 3. Registration blocks disposable email (test@mailinator.com)
    disp_resp = client.post(
        "/accounts/register/",
        data={
            "username": "throwaway_user",
            "email": "test@mailinator.com",
            "password": "StrongOrganPassword!99",
            "password_confirm": "StrongOrganPassword!99",
            "website_url": "",
            "_form_token": make_form_timing_token(),
            "altcha": solve_altcha_challenge(),
        },
    )
    assert disp_resp.status_code == 200
    assert not User.objects.filter(username="throwaway_user").exists()
    assert b"disposable" in disp_resp.content.lower() or b"temporary" in disp_resp.content.lower()

    # 4. Valid registration succeeds
    ok_resp = client.post(
        "/accounts/register/",
        data={
            "username": "legit_organist",
            "email": "legit_organist@example.org",
            "password": "StrongOrganPassword!99",
            "password_confirm": "StrongOrganPassword!99",
            "website_url": "",
            "_form_token": make_form_timing_token(),
            "altcha": solve_altcha_challenge(),
        },
    )
    assert ok_resp.status_code == 302
    assert User.objects.filter(username="legit_organist").exists()


@pytest.mark.django_db
def test_profile_privacy_guest_vs_logged_in(client, user_factory, site_config):
    """Logged-in user sees profile; guest sees privacy notice unless profile_public_to_guests=True."""
    organist = user_factory(
        username="st_sulpice_player",
        bio="Secret bio text for members only",
        vpo_setup="Custom 4-manual Hauptwerk console",
        profile_public_to_logged_in=True,
        profile_public_to_guests=False,
    )
    viewer = user_factory(username="fellow_member")

    profile_url = f"/accounts/u/{organist.username}/"

    # Anonymous guest sees privacy notice, NOT bio or VPO setup
    guest_resp = client.get(profile_url)
    assert guest_resp.status_code == 200
    assert b"Secret bio text for members only" not in guest_resp.content
    assert b"Custom 4-manual Hauptwerk console" not in guest_resp.content

    # Logged-in member sees full profile
    client.force_login(viewer)
    member_resp = client.get(profile_url)
    assert member_resp.status_code == 200
    assert b"Secret bio text for members only" in member_resp.content
    assert b"Custom 4-manual Hauptwerk console" in member_resp.content

    # Enabling profile_public_to_guests lets guests view it
    organist.profile_public_to_guests = True
    organist.save(update_fields=["profile_public_to_guests"])
    client.logout()
    public_guest_resp = client.get(profile_url)
    assert public_guest_resp.status_code == 200
    assert b"Secret bio text for members only" in public_guest_resp.content
    assert b"Custom 4-manual Hauptwerk console" in public_guest_resp.content


@pytest.mark.django_db
def test_catalog_sample_set_create_toggle_own_and_curator_merge(client, user_factory, site_config):
    """Regular user cannot create/edit sample sets (403) but can toggle ownership; Producer creates; Curator merges."""
    member = user_factory(username="catalog_member", trust_level=1)
    producer = user_factory(
        username="catalog_producer",
        role=User.ROLE_SAMPLE_PRODUCER,
        trust_level=1,
    )
    other_owner = user_factory(username="other_owner", trust_level=1)
    curator = user_factory(username="catalog_curator", role=User.ROLE_CURATOR, trust_level=2)

    sample_set_payload = {
        "name": "St. Etienne Caen",
        "producer": "Sonus Paradisi",
        "organ_builder": "Aristide Cavaillé-Coll",
        "location": "Caen",
        "country": "France",
        "year_built": 1885,
        "manuals": 3,
        "pedal_keys": 30,
        "stops": 50,
        "acoustics": SampleSet.Acoustics.WET,
        "description": "Symphone organ in Abbaye aux Hommes.",
    }

    # Regular ROLE_USER cannot create a Sample Set (403)
    client.force_login(member)
    assert client.get("/catalog/sample-sets/new/").status_code == 403
    assert client.post("/catalog/sample-sets/new/", data=sample_set_payload).status_code == 403

    # Sample Owner / Producer creates a canonical Sample Set via view
    client.force_login(producer)
    create_resp = client.post("/catalog/sample-sets/new/", data=sample_set_payload)
    assert create_resp.status_code == 302
    target_ss = SampleSet.objects.get(name="St. Etienne Caen")
    assert target_ss.created_by == producer

    # Regular user cannot edit sample set (403), but CAN toggle ownership
    client.force_login(member)
    assert client.get(f"/catalog/sample-sets/{target_ss.slug}/edit/").status_code == 403
    toggle_resp = client.post(
        f"/catalog/sample-sets/{target_ss.slug}/toggle-own/",
        HTTP_ACCEPT="application/json",
    )
    assert toggle_resp.status_code == 200
    assert toggle_resp.json()["owns"] is True
    assert target_ss.owners.filter(pk=member.pk).exists()

    # Toggle ownership off -> False
    toggle_off = client.post(
        f"/catalog/sample-sets/{target_ss.slug}/toggle-own/",
        HTTP_ACCEPT="application/json",
    )
    assert toggle_off.status_code == 200
    assert toggle_off.json()["owns"] is False
    assert not target_ss.owners.filter(pk=member.pk).exists()

    # Create a duplicate Sample Set with an owner and a linked Recording
    duplicate_ss = SampleSet.objects.create(
        name="Caen St Etienne (Duplicate)",
        producer="Sonus Paradisi",
        organ_builder="Cavaillé-Coll",
        acoustics=SampleSet.Acoustics.WET,
        created_by=other_owner,
    )
    duplicate_ss.owners.add(other_owner)
    rec = Recording.objects.create(
        uploader=other_owner,
        title="Carillon de Westminster",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec.sample_sets.add(duplicate_ss)

    # Regular user cannot merge (403)
    denied_merge = client.post(
        f"/catalog/sample-sets/{duplicate_ss.slug}/merge/",
        data={"target": str(target_ss.pk), "confirm_merge": "on"},
    )
    assert denied_merge.status_code == 403

    # Curator merges duplicate_ss -> target_ss
    client.force_login(curator)
    merge_resp = client.post(
        f"/catalog/sample-sets/{duplicate_ss.slug}/merge/",
        data={"target": str(target_ss.pk), "confirm_merge": "on"},
    )
    assert merge_resp.status_code == 302

    duplicate_ss.refresh_from_db()
    target_ss.refresh_from_db()
    assert duplicate_ss.deleted_at is not None
    assert target_ss.owners.filter(pk=other_owner.pk).exists()
    assert rec.sample_sets.filter(pk=target_ss.pk).exists()
    assert not rec.sample_sets.filter(pk=duplicate_ss.pk).exists()
    assert AuditLog.objects.filter(
        action="catalog.sample_set_merged",
        target_type="sample_set",
        target_id=str(target_ss.pk),
    ).exists()


@pytest.mark.django_db
def test_forum_nested_trees_markdown_xss_and_tl0_link_restriction(user_factory, site_config):
    """Verify nested depth 0/1/2 tree building, XSS sanitization, and TL0 external-link stripping."""
    tl1_user = user_factory(username="forum_veteran", trust_level=1)
    tl0_user = user_factory(username="forum_newbie", trust_level=0)

    cats = ensure_default_categories()
    cat = cats["general-organ-music-talk"]
    topic = ForumTopic.objects.create(
        category=cat,
        title="Registration discussion for Franck Choral No. 3",
        author=tl1_user,
    )

    p0, _ = create_forum_post(topic, tl1_user, "Depth 0 opening post with **bold** text.")
    assert p0 is not None and p0.depth == 0

    p1, _ = create_forum_post(topic, tl1_user, "Depth 1 reply to opening.", parent=p0)
    assert p1 is not None and p1.depth == 1

    p2, _ = create_forum_post(topic, tl1_user, "Depth 2 nested reply.", parent=p1)
    assert p2 is not None and p2.depth == 2

    tree = build_post_tree(topic.posts.select_related("author").order_by("created_at"))
    assert len(tree) == 1
    assert tree[0]["post"].pk == p0.pk
    assert tree[0]["visual_depth"] == 0
    assert len(tree[0]["children"]) == 1
    assert tree[0]["children"][0]["post"].pk == p1.pk
    assert tree[0]["children"][0]["visual_depth"] == 1
    assert len(tree[0]["children"][0]["children"]) == 1
    assert tree[0]["children"][0]["children"][0]["post"].pk == p2.pk
    assert tree[0]["children"][0]["children"][0]["visual_depth"] == 2

    # Markdown XSS sanitization
    rendered = render_markdown("Hello <script>alert(1)</script> **world** <img src=x onerror=alert(2)>")
    assert "<script" not in rendered.lower()
    assert "alert(1)" not in rendered
    assert "onerror" not in rendered.lower()
    assert "<strong>world</strong>" in rendered

    # TL0 external link restriction
    had_links, cleaned = strip_external_links_if_tl0(
        tl0_user,
        "Check out [my site](https://spam.example.com) and http://evil.test/page",
    )
    assert had_links is True
    assert "https://spam.example.com" not in cleaned
    assert "http://evil.test/page" not in cleaned
    assert "[link removed]" in cleaned

    # TL1 user retains links
    had_links_tl1, cleaned_tl1 = strip_external_links_if_tl0(
        tl1_user,
        "See https://imslp.org/wiki/Main_Page",
    )
    assert had_links_tl1 is False
    assert "https://imslp.org/wiki/Main_Page" in cleaned_tl1

    # End-to-end via create_forum_post for TL0
    tl0_post, notice = create_forum_post(
        topic,
        tl0_user,
        "Nice playing! Visit https://spam.example.org for cheap pipes.",
        parent=p0,
    )
    assert tl0_post is not None
    assert "https://spam.example.org" not in tl0_post.body_markdown
    assert "[link removed]" in tl0_post.body_markdown
    assert "Trust Level 1" in notice


@pytest.mark.django_db
def test_curated_reactions_and_notifications(client, user_factory, site_config):
    """Toggle +1 and Applause via JSON POST on Recording, SampleSet, and ForumPost; verify counts & notifications."""
    owner = user_factory(username="content_owner", trust_level=1)
    reactor = user_factory(username="enthusiastic_listener", trust_level=1)

    ss = SampleSet.objects.create(
        name="Rotterdam Laurenskerk",
        producer="Sonus Paradisi",
        created_by=owner,
    )
    rec = Recording.objects.create(
        uploader=owner,
        title="Passacaglia and Fugue in C Minor",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    cats = ensure_default_categories()
    topic = ForumTopic.objects.create(
        category=cats["general-organ-music-talk"],
        title="Pedal technique tips",
        author=owner,
    )
    post = ForumPost.objects.create(
        topic=topic,
        author=owner,
        body_markdown="Use heel-toe on the pedalboard.",
    )

    client.force_login(reactor)

    targets = [
        (Reaction.TARGET_RECORDING, rec),
        (Reaction.TARGET_SAMPLE_SET, ss),
        (Reaction.TARGET_FORUM_POST, post),
    ]

    for target_type, obj in targets:
        # Toggle plus_one ON
        r1 = client.post(
            "/interactions/react/",
            data=json.dumps(
                {
                    "target_type": target_type,
                    "target_id": str(obj.pk),
                    "reaction": "plus_one",
                }
            ),
            content_type="application/json",
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["ok"] is True
        assert d1["active"] is True
        assert d1["count"] == 1
        assert d1["total_count"] == 1

        # Toggle applause ON
        r2 = client.post(
            "/interactions/react/",
            data=json.dumps(
                {
                    "target_type": target_type,
                    "target_id": str(obj.pk),
                    "reaction": "applause",
                }
            ),
            content_type="application/json",
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["ok"] is True
        assert d2["active"] is True
        assert d2["count"] == 1
        assert d2["total_count"] == 2

        obj.refresh_from_db()
        assert obj.reaction_count == 2

        # Toggle plus_one OFF
        r3 = client.post(
            "/interactions/react/",
            data=json.dumps(
                {
                    "target_type": target_type,
                    "target_id": str(obj.pk),
                    "reaction": "plus_one",
                }
            ),
            content_type="application/json",
        )
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["ok"] is True
        assert d3["active"] is False
        assert d3["count"] == 0
        assert d3["total_count"] == 1

        obj.refresh_from_db()
        assert obj.reaction_count == 1

    # Owner received deduplicated reaction notifications (1 per target x 3 targets = 3)
    notifs = Notification.objects.filter(recipient=owner, kind=Notification.KIND_REACTION)
    assert notifs.count() == 3

    # Re-toggling a reaction ON within the 60-minute window must not create duplicate spam notifications
    r_toggle_again = client.post(
        "/interactions/react/",
        data=json.dumps(
            {
                "target_type": "recording",
                "target_id": str(rec.pk),
                "reaction": "plus_one",
            }
        ),
        content_type="application/json",
    )
    assert r_toggle_again.status_code == 200
    assert r_toggle_again.json()["active"] is True
    assert Notification.objects.filter(recipient=owner, kind=Notification.KIND_REACTION).count() == 3


@pytest.mark.django_db
def test_play_counting_dedup_and_bot_filter(client, user_factory, site_config):
    """POST /recordings/<id>/play/ increments once, deduplicates repeat calls, and ignores Googlebot."""
    uploader = user_factory(username="play_uploader")
    listener = user_factory(username="play_listener")
    rec = Recording.objects.create(
        uploader=uploader,
        title="Toccata in F Major",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    play_url = f"/recordings/{rec.pk}/play/"
    browser_ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Firefox/130.0"

    # Bot User-Agent is ignored
    bot_resp = client.post(play_url, HTTP_USER_AGENT="Googlebot/2.1 (+http://www.google.com/bot.html)")
    assert bot_resp.status_code == 200
    assert bot_resp.json()["counted"] is False
    assert bot_resp.json()["play_count"] == 0

    # Real user play counts once
    client.force_login(listener)
    p1 = client.post(play_url, HTTP_USER_AGENT=browser_ua, REMOTE_ADDR="198.51.100.10")
    assert p1.status_code == 200
    assert p1.json()["counted"] is True
    assert p1.json()["play_count"] == 1

    # Repeat call from same user/IP is deduplicated
    p2 = client.post(play_url, HTTP_USER_AGENT=browser_ua, REMOTE_ADDR="198.51.100.10")
    assert p2.status_code == 200
    assert p2.json()["counted"] is False
    assert p2.json()["play_count"] == 1

    rec.refresh_from_db()
    assert rec.play_count == 1


@pytest.mark.django_db
def test_search_diacritics_and_facets(user_factory, site_config):
    """Verify diacritic-insensitive SQLite FTS5 search ('Durufle', 'Cavaille') and facet filtering."""
    uploader = user_factory(username="french_organist")

    composer_durufle = Composer.objects.create(name="Maurice Duruflé")
    composer_bach = Composer.objects.create(name="Johann Sebastian Bach")

    ss_cc = SampleSet.objects.create(
        name="Saint-Étienne-du-Mont Cavaillé-Coll",
        producer="Sonus Paradisi",
        organ_builder="Aristide Cavaillé-Coll",
        acoustics=SampleSet.Acoustics.WET,
    )
    ss_schnitger = SampleSet.objects.create(
        name="St. Laurens Schnitger",
        producer="Piotr Grabowski",
        organ_builder="Arp Schnitger",
        acoustics=SampleSet.Acoustics.DRY,
    )

    rec_durufle = Recording.objects.create(
        uploader=uploader,
        title="Prélude et Fugue sur le nom d'Alain",
        composer=composer_durufle,
        acoustics=Recording.ACOUSTICS_WET,
        allow_download=True,
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec_durufle.sample_sets.add(ss_cc)

    rec_bach = Recording.objects.create(
        uploader=uploader,
        title="Trio Sonata No. 1",
        composer=composer_bach,
        acoustics=Recording.ACOUSTICS_DRY,
        allow_download=False,
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec_bach.sample_sets.add(ss_schnitger)

    indexed = rebuild_fts5_index()
    assert indexed >= 2

    # Diacritic-insensitive search for "Durufle"
    res_durufle = list(SearchService.search({"q": "Durufle"}))
    assert [r.pk for r in res_durufle] == [rec_durufle.pk]

    # Diacritic-insensitive search for "Cavaille"
    res_cavaille = list(SearchService.search({"q": "Cavaille"}))
    assert [r.pk for r in res_cavaille] == [rec_durufle.pk]

    # Facet filtering: acoustics, sample_set, allow_download
    res_wet = list(SearchService.search({"acoustics": Recording.ACOUSTICS_WET}))
    assert [r.pk for r in res_wet] == [rec_durufle.pk]

    res_ss = list(SearchService.search({"sample_set": str(ss_cc.pk)}))
    assert [r.pk for r in res_ss] == [rec_durufle.pk]

    res_dl = list(SearchService.search({"allow_download": "1"}))
    assert [r.pk for r in res_dl] == [rec_durufle.pk]

    # Combined FTS + conflicting facet returns empty
    res_empty = list(SearchService.search({"q": "Durufle", "acoustics": Recording.ACOUSTICS_DRY}))
    assert res_empty == []


@pytest.mark.django_db
def test_recitals_playlists_dms_and_user_blocking(client, user_factory, site_config):
    """Create Recital & Playlist with tracks; send DM & check Notification; UserBlock blocks subsequent DM."""
    alice = user_factory(username="alice_organ", trust_level=1)
    bob = user_factory(username="bob_organ", trust_level=1)

    rec1 = Recording.objects.create(
        uploader=alice,
        title="Movement I: Allegro",
        duration_sec=240,
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec2 = Recording.objects.create(
        uploader=alice,
        title="Movement II: Adagio",
        duration_sec=300,
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )

    client.force_login(alice)

    # Create Recital and add 2 movements
    r_create = client.post(
        "/recitals/new/",
        data={"title": "Widor Symphony No. 5", "description": "Full symphony", "is_public": "on"},
    )
    assert r_create.status_code == 302
    recital = Recital.objects.get(title="Widor Symphony No. 5")

    r_add1 = client.post(
        f"/recitals/{recital.pk}/add-item/",
        data={"recording_id": str(rec1.pk), "movement_label": "I. Allegro vivace"},
    )
    assert r_add1.status_code == 302
    r_add2 = client.post(
        f"/recitals/{recital.pk}/add-item/",
        data={"recording_id": str(rec2.pk), "movement_label": "II. Allegro cantabile"},
    )
    assert r_add2.status_code == 302
    assert recital.items.count() == 2

    # Create Playlist and add track
    p_create = client.post(
        "/playlists/new/",
        data={"title": "Sunday Vespers", "description": "Calm repertoire", "is_public": "on"},
    )
    assert p_create.status_code == 302
    playlist = Playlist.objects.get(title="Sunday Vespers")

    p_add = client.post(
        "/playlists/add-item/",
        data={"playlist_id": str(playlist.pk), "recording_id": str(rec1.pk)},
    )
    assert p_add.status_code == 302
    assert playlist.items.count() == 1

    # Send DM from alice -> bob via view & verify Notification created
    dm_resp = client.post(
        "/interactions/messages/new/",
        data={
            "recipient": bob.username,
            "subject": "Great registration",
            "body_markdown": "Loved the **Bombarde 16'** on the pedal!",
        },
    )
    assert dm_resp.status_code == 302
    assert DirectMessage.objects.filter(sender=alice, recipient=bob).count() == 1
    assert Notification.objects.filter(recipient=bob, actor=alice, kind=Notification.KIND_DM).exists()

    # Bob blocks Alice via UserBlock
    UserBlock.objects.create(blocker=bob, blocked=alice)

    # Subsequent DM from alice -> bob is rejected
    dm_obj, err = send_direct_message(
        sender=alice,
        recipient=bob,
        body_markdown="Following up after being blocked.",
        subject="Blocked test",
    )
    assert dm_obj is None
    assert "cannot send" in err.lower()
    assert DirectMessage.objects.filter(sender=alice, recipient=bob).count() == 1


@pytest.mark.django_db
def test_safe_spam_nuke_and_restore(user_factory, site_config, isolated_storage_settings):
    """safe_spam_nuke bans user, soft-deletes content, schedules purge_after without deleting files; restore reverses cleanly."""
    mod = user_factory(username="chief_mod", role=User.ROLE_MODERATOR, is_staff=True, trust_level=2)
    spammer = user_factory(username="mistaken_user", trust_level=1)

    rec = Recording.objects.create(
        uploader=spammer,
        title="Suspicious Recording",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )

    hot_storage = LocalStorage()
    opus_key = f"recordings/{rec.pk}/stream.webm"
    opus_path = hot_storage.resolve_path(opus_key)
    opus_path.parent.mkdir(parents=True, exist_ok=True)
    opus_path.write_bytes(b"fake-opus-stream-bytes")

    asset = MediaAsset.objects.create(
        recording=rec,
        role=MediaAsset.ROLE_STREAM_OPUS,
        storage_tier=MediaAsset.TIER_HOT,
        storage_backend=MediaAsset.BACKEND_LOCAL,
        object_key=opus_key,
        size_bytes=opus_path.stat().st_size,
    )

    cats = ensure_default_categories()
    topic = ForumTopic.objects.create(
        category=cats["general-organ-music-talk"],
        title="Spammer Thread",
        author=spammer,
    )
    post = ForumPost.objects.create(
        topic=topic,
        author=spammer,
        body_markdown="Suspicious post body",
    )

    # Execute safe_spam_nuke
    nuke_counts = safe_spam_nuke(mod, spammer, reason="Suspected spam wave")
    assert nuke_counts["recordings_soft_deleted"] == 1
    assert nuke_counts["forum_posts_soft_deleted"] == 1
    assert nuke_counts["media_assets_scheduled_for_purge"] == 1

    spammer.refresh_from_db()
    rec.refresh_from_db()
    post.refresh_from_db()
    topic.refresh_from_db()
    asset.refresh_from_db()

    assert spammer.is_banned is True
    assert spammer.is_active is False
    assert spammer.deleted_at is not None
    assert rec.deleted_at is not None
    assert post.deleted_at is not None
    assert topic.deleted_at is not None
    assert asset.purge_after is not None
    assert asset.purge_after > timezone.now()
    # Physical file MUST still exist and asset must not be marked physically deleted yet
    assert asset.deleted_at is None
    assert opus_path.is_file()
    assert AuditLog.objects.filter(action="user.safe_spam_nuke", target_id=str(spammer.pk)).exists()

    # Restore from nuke
    restore_counts = restore_user_from_nuke(mod, spammer)
    assert restore_counts["recordings_restored"] == 1
    assert restore_counts["forum_posts_restored"] == 1
    assert restore_counts["media_assets_restored"] == 1

    spammer.refresh_from_db()
    rec.refresh_from_db()
    post.refresh_from_db()
    topic.refresh_from_db()
    asset.refresh_from_db()

    assert spammer.is_banned is False
    assert spammer.is_active is True
    assert spammer.deleted_at is None
    assert rec.deleted_at is None
    assert post.deleted_at is None
    assert topic.deleted_at is None
    assert asset.purge_after is None
    assert asset.deleted_at is None
    assert opus_path.is_file()
    assert AuditLog.objects.filter(action="user.restore_from_nuke", target_id=str(spammer.pk)).exists()


@pytest.mark.django_db
def test_gdpr_account_deletion_and_physical_purge(user_factory, site_config):
    """delete_account_gdpr scrubs PII, anonymizes ForumPost, marks Recording deleted & purges hot + cold files."""
    user = user_factory(
        username="gdpr_departing",
        email="personal.name@example.org",
        first_name="Jean",
        last_name="Langlais",
        bio="Personal bio",
        location="Paris",
        vpo_setup="My private console",
    )

    rec = Recording.objects.create(
        uploader=user,
        title="Hymne d'Actions de Grâces",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )

    hot_storage = LocalStorage()
    cold_archive = LocalColdArchive()

    opus_key = f"recordings/{rec.pk}/stream.webm"
    opus_path = hot_storage.resolve_path(opus_key)
    opus_path.parent.mkdir(parents=True, exist_ok=True)
    opus_path.write_bytes(b"hot-opus-bytes")

    flac_key = f"recordings/{rec.pk}/master.flac"
    flac_path = cold_archive.resolve_path(flac_key)
    flac_path.parent.mkdir(parents=True, exist_ok=True)
    flac_path.write_bytes(b"cold-flac-bytes")

    hot_asset = MediaAsset.objects.create(
        recording=rec,
        role=MediaAsset.ROLE_STREAM_OPUS,
        storage_tier=MediaAsset.TIER_HOT,
        storage_backend=MediaAsset.BACKEND_LOCAL,
        object_key=opus_key,
        size_bytes=opus_path.stat().st_size,
    )
    cold_asset = MediaAsset.objects.create(
        recording=rec,
        role=MediaAsset.ROLE_ARCHIVE_FLAC,
        storage_tier=MediaAsset.TIER_COLD,
        storage_backend=MediaAsset.BACKEND_LOCAL,
        object_key=flac_key,
        size_bytes=flac_path.stat().st_size,
        archive_verified=True,
    )

    cats = ensure_default_categories()
    topic = ForumTopic.objects.create(
        category=cats["general-organ-music-talk"],
        title="Preserved thread",
        author=user,
    )
    post = ForumPost.objects.create(
        topic=topic,
        author=user,
        body_markdown="Helpful organ registration comment that should remain for thread coherence.",
    )

    summary = delete_account_gdpr(user)
    assert summary["recordings_deleted"] == 1
    assert summary["forum_posts_anonymized"] == 1
    assert summary["media_assets_scheduled_for_purge"] == 2

    user.refresh_from_db()
    rec.refresh_from_db()
    post.refresh_from_db()
    hot_asset.refresh_from_db()
    cold_asset.refresh_from_db()

    # PII scrubbed
    assert user.is_active is False
    assert user.deleted_at is not None
    assert user.username.startswith("deleted_")
    assert user.email.endswith("@deleted.invalid")
    assert user.first_name == ""
    assert user.last_name == ""
    assert user.bio == ""
    assert user.location == ""
    assert user.vpo_setup == ""
    assert not user.has_usable_password()

    # Forum post anonymized while preserving body
    assert post.is_anonymized is True
    assert post.display_author == "[deleted]"
    assert "Helpful organ registration" in post.body_markdown

    # Recording deleted & assets scheduled for immediate purge
    assert rec.status == Recording.STATUS_DELETED
    assert rec.deleted_at is not None
    assert hot_asset.purge_after is not None
    assert cold_asset.purge_after is not None
    assert hot_asset.purge_after <= timezone.now() + timedelta(seconds=1)
    assert cold_asset.purge_after <= timezone.now() + timedelta(seconds=1)

    # Running purge_expired_assets physically deletes files from BOTH Hot Storage and Cold Archive
    purged = purge_expired_assets()
    assert purged == 2

    hot_asset.refresh_from_db()
    cold_asset.refresh_from_db()
    assert hot_asset.deleted_at is not None
    assert cold_asset.deleted_at is not None
    assert not opus_path.exists()
    assert not flac_path.exists()


@pytest.mark.django_db
def test_sample_set_detail_embedded_forum_and_moderation_approval(client, user_factory, site_config):
    """Verify embedded forum post tree renders on SampleSet detail and moderator approval clears is_pending_mod."""
    from apps.core.models import ModerationItem
    from apps.core.moderation_service import resolve_moderation_item
    from apps.forum.services import ensure_sample_set_topic

    mod = user_factory(username="approval_mod", role=User.ROLE_MODERATOR, trust_level=2)
    tl0 = user_factory(username="tl0_contributor", trust_level=0)

    ss = SampleSet.objects.create(
        name="Alkmaar St. Laurens",
        producer="Sonus Paradisi",
        created_by=tl0,
        is_pending_mod=True,
    )
    mod_item = ModerationItem.objects.create(
        reason=ModerationItem.Reason.TL0_HOLD,
        status=ModerationItem.Status.PENDING,
        target_type=ModerationItem.TargetType.SAMPLE_SET,
        target_id=str(ss.pk),
        reported_by=tl0,
        details="Pending sample set approval",
    )

    resolve_moderation_item(mod, mod_item, approve=True, note="Looks great")
    ss.refresh_from_db()
    tl0.refresh_from_db()
    assert ss.is_pending_mod is False
    assert tl0.trust_level == 1

    # Add a comment in the sample set's linked topic and verify it renders on sample_set_detail
    topic = ensure_sample_set_topic(ss)
    post, _ = create_forum_post(topic, tl0, "Incredible Schnitger plenum sound!")
    assert post is not None

    resp = client.get(ss.get_absolute_url())
    assert resp.status_code == 200
    assert b"Incredible Schnitger plenum sound!" in resp.content

