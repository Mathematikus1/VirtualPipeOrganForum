"""Comprehensive tests for Sample Owner/Producer role, Free-Text Curation, Forum Thread
comment bugfix, Email Verification, TOTP 2FA, WebAuthn Passkeys, OAuth 2.0 + PKCE,
and production safety checks.
"""
from __future__ import annotations

import io
import json
import re
import secrets
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pyotp
import pytest
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from webauthn.helpers import bytes_to_base64url

from apps.accounts.models import (
    EmailVerificationToken,
    SocialAccount,
    User,
    UserPasskey,
    UserRecoveryCode,
    UserTOTPDevice,
)
from apps.catalog.models import Composer, LiturgicalSeason, PeriodGenre, SampleSet
from apps.core.models import AuditLog
from apps.forum.models import ForumTopic
from apps.forum.services import create_forum_post, ensure_default_categories
from apps.recordings.models import Recording
from tests.conftest import make_form_timing_token, solve_altcha_challenge


@pytest.fixture(autouse=True)
def _clear_rate_limit_cache():
    cache.clear()
    yield
    cache.clear()


def _sample_set_post_data(name: str = "Silbermann Freiberg", producer: str = "Sonus Paradisi") -> dict:
    return {
        "name": name,
        "producer": producer,
        "organ_builder": "Gottfried Silbermann",
        "location": "Freiberg",
        "country": "Germany",
        "year_built": 1714,
        "manuals": 3,
        "pedal_keys": 27,
        "stops": 45,
        "acoustics": SampleSet.Acoustics.WET,
        "description": "Historic Baroque organ.",
    }


# =============================================================================
# 1. Sample Owner / Producer Role
# =============================================================================


@pytest.mark.django_db
def test_sample_set_permissions_regular_user_vs_producer_and_staff_roles(
    client, user_factory, site_config
):
    """Verify ROLE_USER is blocked from create/edit, while ROLE_SAMPLE_PRODUCER and
    Curator/Moderator/Admin can create/edit without gaining merge/curation privileges.
    """
    regular_user = user_factory(username="plain_organist", role=User.ROLE_USER, trust_level=2)
    producer_user = user_factory(
        username="sample_maker", role=User.ROLE_SAMPLE_PRODUCER, trust_level=1
    )
    curator_user = user_factory(username="catalog_cur", role=User.ROLE_CURATOR, trust_level=2)
    mod_user = user_factory(username="catalog_mod", role=User.ROLE_MODERATOR, trust_level=2)
    admin_user = user_factory(username="catalog_adm", role=User.ROLE_ADMIN, trust_level=2)

    # Even if a regular user is recorded as created_by (e.g. legacy data), they still get 403 on edit.
    existing_ss = SampleSet.objects.create(
        name="Legacy Organ Set",
        producer="Legacy Co",
        created_by=regular_user,
    )

    create_url = reverse("catalog:sample_set_create")
    list_url = reverse("catalog:sample_set_list")
    edit_url = reverse("catalog:sample_set_edit", kwargs={"slug": existing_ss.slug})
    merge_url = reverse("catalog:sample_set_merge", kwargs={"slug": existing_ss.slug})
    curation_url = reverse("catalog:freetext_curation")

    # 1) Plain ROLE_USER: 403 on create (GET/POST) and edit (GET/POST); no "+ Add Sample Set" button
    client.force_login(regular_user)
    list_resp = client.get(list_url)
    assert list_resp.status_code == 200
    assert "+ Add Sample Set" not in list_resp.content.decode("utf-8")

    assert client.get(create_url).status_code == 403
    assert client.post(create_url, data=_sample_set_post_data("Blocked Organ")).status_code == 403
    assert not SampleSet.objects.filter(name="Blocked Organ").exists()

    assert client.get(edit_url).status_code == 403
    assert (
        client.post(edit_url, data=_sample_set_post_data("Hacked Organ Name")).status_code == 403
    )
    existing_ss.refresh_from_db()
    assert existing_ss.name == "Legacy Organ Set"

    # 2) ROLE_SAMPLE_PRODUCER: sees "+ Add Sample Set", can create & edit, STILL 403 on merge & curation
    client.force_login(producer_user)
    prod_list_resp = client.get(list_url)
    assert prod_list_resp.status_code == 200
    assert "+ Add Sample Set" in prod_list_resp.content.decode("utf-8")

    assert client.get(create_url).status_code == 200
    prod_create = client.post(create_url, data=_sample_set_post_data("Producer Organ I"))
    assert prod_create.status_code == 302
    created_ss = SampleSet.objects.get(name="Producer Organ I")
    assert created_ss.created_by == producer_user

    # Producer can edit their own SampleSet, but gets 403 on another user's SampleSet unless listed in maintainers
    own_edit_url = reverse("catalog:sample_set_edit", kwargs={"slug": created_ss.slug})
    assert client.get(own_edit_url).status_code == 200
    assert (
        client.post(
            own_edit_url,
            data=_sample_set_post_data("Producer Organ I Revised", producer="Test Producer"),
        ).status_code
        == 302
    )
    created_ss.refresh_from_db()
    assert created_ss.name == "Producer Organ I Revised"

    assert client.get(edit_url).status_code == 403
    assert (
        client.post(
            edit_url,
            data=_sample_set_post_data("Unauthorized Producer Edit", producer="Legacy Co"),
        ).status_code
        == 403
    )

    # Once added to maintainers, producer can edit existing_ss
    existing_ss.maintainers.add(producer_user)
    assert client.get(edit_url).status_code == 200
    prod_edit = client.post(
        edit_url,
        data=_sample_set_post_data("Legacy Organ Set Updated", producer="Legacy Co"),
    )
    assert prod_edit.status_code == 302
    existing_ss.refresh_from_db()
    assert existing_ss.name == "Legacy Organ Set Updated"

    # Still forbidden from curator merge and moderator free-text curation
    assert client.get(merge_url).status_code == 403
    assert (
        client.post(
            merge_url, data={"target": str(created_ss.pk), "confirm_merge": "on"}
        ).status_code
        == 403
    )
    assert client.get(curation_url).status_code == 403

    # 3) Curator, Moderator, and Admin can all create and edit sample sets
    for role_user, label in [
        (curator_user, "Curator"),
        (mod_user, "Moderator"),
        (admin_user, "Admin"),
    ]:
        client.force_login(role_user)
        assert client.get(create_url).status_code == 200
        resp_c = client.post(create_url, data=_sample_set_post_data(f"{label} Organ"))
        assert resp_c.status_code == 302
        ss_obj = SampleSet.objects.get(name=f"{label} Organ")
        ss_edit_url = reverse("catalog:sample_set_edit", kwargs={"slug": ss_obj.slug})
        assert client.get(ss_edit_url).status_code == 200
        resp_e = client.post(
            ss_edit_url, data=_sample_set_post_data(f"{label} Organ Edited")
        )
        assert resp_e.status_code == 302
        ss_obj.refresh_from_db()
        assert ss_obj.name == f"{label} Organ Edited"


# =============================================================================
# 2. Free-Text Metadata Curation View
# =============================================================================


@pytest.mark.django_db
def test_freetext_curation_access_control_and_tabs(client, user_factory, site_config):
    """Only Moderators and Admins can access free-text curation endpoints; all 4 tabs render grouped data."""
    regular = user_factory(username="cur_regular", role=User.ROLE_USER)
    producer = user_factory(username="cur_producer", role=User.ROLE_SAMPLE_PRODUCER)
    curator = user_factory(username="cur_curator", role=User.ROLE_CURATOR)
    mod = user_factory(username="cur_mod", role=User.ROLE_MODERATOR)
    admin = user_factory(username="cur_admin", role=User.ROLE_ADMIN)

    Recording.objects.create(
        uploader=regular,
        title="Praeludium in G Minor",
        composer_freetext="Dietrich Buxtehude",
        period_genre_freetext="North German Baroque",
        liturgical_season_freetext="Epiphanytide",
        tags="baroq, pedal-solo",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    Recording.objects.create(
        uploader=regular,
        title="Ciacona in E Minor",
        composer_freetext="dietrich buxtehude",
        period_genre_freetext="north german baroque",
        liturgical_season_freetext="epiphanytide",
        tags="Baroq",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )

    curation_url = reverse("catalog:freetext_curation")
    promote_url = reverse("catalog:freetext_promote")
    merge_url = reverse("catalog:freetext_merge")

    # Regular user, Producer, and Curator all receive 403
    for unauthorized in (regular, producer, curator):
        client.force_login(unauthorized)
        assert client.get(curation_url).status_code == 403
        assert (
            client.post(
                promote_url,
                data={
                    "category": "composer",
                    "freetext_value": "Dietrich Buxtehude",
                    "canonical_name": "Dietrich Buxtehude",
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                merge_url,
                data={
                    "category": "tags",
                    "freetext_value": "baroq",
                    "target_tag": "baroque",
                },
            ).status_code
            == 403
        )

    # Moderator and Admin get 200 across all 4 tabs and see grouped entries + counts
    for authorized in (mod, admin):
        client.force_login(authorized)
        for tab, expected_text in [
            ("composer", "Dietrich Buxtehude"),
            ("period_genre", "North German Baroque"),
            ("liturgical_season", "Epiphanytide"),
            ("tags", "baroq"),
        ]:
            resp = client.get(f"{curation_url}?tab={tab}")
            assert resp.status_code == 200
            html = resp.content.decode("utf-8")
            assert expected_text in html
            assert "2 recordings" in html


@pytest.mark.django_db
def test_freetext_curation_promote_and_merge_workflows(client, user_factory, site_config):
    """Test promote & merge for composers, periods/genres, liturgical seasons, and tags."""
    uploader = user_factory(username="meta_uploader", role=User.ROLE_USER)
    mod = user_factory(username="meta_mod", role=User.ROLE_MODERATOR)
    client.force_login(mod)

    promote_url = reverse("catalog:freetext_promote")
    merge_url = reverse("catalog:freetext_merge")

    # --- A. Composer: Promote case variants & Merge typo ---
    bach = Composer.objects.create(name="Johann Sebastian Bach", sort_name="Bach, Johann Sebastian")
    rec_bux_1 = Recording.objects.create(
        uploader=uploader,
        title="BuxWV 149",
        composer_freetext="Dietrich Buxtehude",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec_bux_2 = Recording.objects.create(
        uploader=uploader,
        title="BuxWV 160",
        composer_freetext="dietrich buxtehude",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec_bach_typo = Recording.objects.create(
        uploader=uploader,
        title="BWV 542",
        composer_freetext="J.S. Bch",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )

    resp_prom_comp = client.post(
        promote_url,
        data={
            "category": "composer",
            "freetext_value": "Dietrich Buxtehude",
            "canonical_name": "Dietrich Buxtehude",
            "sort_name": "Buxtehude, Dietrich",
        },
    )
    assert resp_prom_comp.status_code == 302
    new_composer = Composer.objects.get(name="Dietrich Buxtehude")
    assert new_composer.sort_name == "Buxtehude, Dietrich"

    rec_bux_1.refresh_from_db()
    rec_bux_2.refresh_from_db()
    assert rec_bux_1.composer == new_composer
    assert rec_bux_2.composer == new_composer
    assert rec_bux_1.composer_freetext == ""
    assert rec_bux_2.composer_freetext == ""
    assert AuditLog.objects.filter(
        action="catalog.freetext_promoted",
        target_type="composer",
        target_id=str(new_composer.id),
    ).exists()

    # Merge typo "J.S. Bch" -> existing Bach
    resp_merge_comp = client.post(
        merge_url,
        data={
            "category": "composer",
            "freetext_value": "J.S. Bch",
            "target_id": str(bach.id),
        },
    )
    assert resp_merge_comp.status_code == 302
    rec_bach_typo.refresh_from_db()
    assert rec_bach_typo.composer == bach
    assert rec_bach_typo.composer_freetext == ""
    assert AuditLog.objects.filter(
        action="catalog.freetext_merged",
        target_type="composer",
        target_id=str(bach.id),
    ).exists()

    # --- B. Period/Genre: Promote & Merge ---
    romantic = PeriodGenre.objects.create(name="French Romantic")
    rec_pg_prom = Recording.objects.create(
        uploader=uploader,
        title="Stylus Phantasticus Piece",
        period_genre_freetext="Stylus Phantasticus",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec_pg_merge = Recording.objects.create(
        uploader=uploader,
        title="Symphonie No. 5",
        period_genre_freetext="Fr. Romantic",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )

    assert (
        client.post(
            promote_url,
            data={
                "category": "period_genre",
                "freetext_value": "Stylus Phantasticus",
                "canonical_name": "Stylus Phantasticus",
            },
        ).status_code
        == 302
    )
    promoted_pg = PeriodGenre.objects.get(name="Stylus Phantasticus")
    rec_pg_prom.refresh_from_db()
    assert rec_pg_prom.period_genre == promoted_pg
    assert rec_pg_prom.period_genre_freetext == ""
    assert AuditLog.objects.filter(
        action="catalog.freetext_promoted",
        target_type="period_genre",
        target_id=str(promoted_pg.id),
    ).exists()

    assert (
        client.post(
            merge_url,
            data={
                "category": "period_genre",
                "freetext_value": "Fr. Romantic",
                "target_id": str(romantic.id),
            },
        ).status_code
        == 302
    )
    rec_pg_merge.refresh_from_db()
    assert rec_pg_merge.period_genre == romantic
    assert rec_pg_merge.period_genre_freetext == ""
    assert AuditLog.objects.filter(
        action="catalog.freetext_merged",
        target_type="period_genre",
        target_id=str(romantic.id),
    ).exists()

    # --- C. Liturgical Season: Promote & Merge ---
    advent = LiturgicalSeason.objects.create(name="Advent")
    rec_ls_prom = Recording.objects.create(
        uploader=uploader,
        title="Pentecost Improvisation",
        liturgical_season_freetext="Whitsunday",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec_ls_merge = Recording.objects.create(
        uploader=uploader,
        title="Nun komm der Heiden Heiland",
        liturgical_season_freetext="Advnt",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )

    assert (
        client.post(
            promote_url,
            data={
                "category": "liturgical_season",
                "freetext_value": "Whitsunday",
                "canonical_name": "Pentecost",
            },
        ).status_code
        == 302
    )
    promoted_ls = LiturgicalSeason.objects.get(name="Pentecost")
    rec_ls_prom.refresh_from_db()
    assert rec_ls_prom.liturgical_season == promoted_ls
    assert rec_ls_prom.liturgical_season_freetext == ""
    assert AuditLog.objects.filter(
        action="catalog.freetext_promoted",
        target_type="liturgical_season",
        target_id=str(promoted_ls.id),
    ).exists()

    assert (
        client.post(
            merge_url,
            data={
                "category": "liturgical_season",
                "freetext_value": "Advnt",
                "target_id": str(advent.id),
            },
        ).status_code
        == 302
    )
    rec_ls_merge.refresh_from_db()
    assert rec_ls_merge.liturgical_season == advent
    assert rec_ls_merge.liturgical_season_freetext == ""
    assert AuditLog.objects.filter(
        action="catalog.freetext_merged",
        target_type="liturgical_season",
        target_id=str(advent.id),
    ).exists()

    # --- D. Tags: Merge/rename with case-insensitive dedup + Promote tag to PeriodGenre ---
    rec_tag_1 = Recording.objects.create(
        uploader=uploader,
        title="Fugue in C",
        tags="baroq, Baroque, fugue",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec_tag_2 = Recording.objects.create(
        uploader=uploader,
        title="Prelude in D",
        tags="Baroq, neoclassical",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )

    assert (
        client.post(
            merge_url,
            data={
                "category": "tags",
                "freetext_value": "baroq",
                "target_tag": "baroque",
            },
        ).status_code
        == 302
    )
    rec_tag_1.refresh_from_db()
    rec_tag_2.refresh_from_db()
    # Case-insensitive deduplication: "baroq, Baroque, fugue" -> "baroque, fugue"
    assert rec_tag_1.tags == "baroque, fugue"
    assert rec_tag_2.tags == "baroque, neoclassical"
    assert AuditLog.objects.filter(action="catalog.tag_merged", target_id="baroque").exists()

    # Promote tag "neoclassical" into canonical PeriodGenre and remove tag
    assert (
        client.post(
            promote_url,
            data={
                "category": "tags",
                "freetext_value": "neoclassical",
                "canonical_name": "Neoclassical",
                "target_taxonomy": "period_genre",
                "remove_tag": "1",
            },
        ).status_code
        == 302
    )
    neo_pg = PeriodGenre.objects.get(name="Neoclassical")
    rec_tag_2.refresh_from_db()
    assert rec_tag_2.period_genre == neo_pg
    assert rec_tag_2.tags == "baroque"
    assert AuditLog.objects.filter(
        action="catalog.freetext_promoted",
        target_type="period_genre",
        target_id=str(neo_pg.id),
    ).exists()


# =============================================================================
# 3. Forum Thread Comment Bugfix
# =============================================================================


@pytest.mark.django_db
def test_forum_nested_thread_template_comment_not_leaked_in_html(
    client, user_factory, site_config
):
    """Ensure Django multi-line {% comment %} is used in nested_thread.html so '{#' and
    comment text never leak into forum topic, recording detail, or sample set detail HTML.
    """
    user = user_factory(username="thread_reader", trust_level=1)
    cats = ensure_default_categories()

    ss = SampleSet.objects.create(
        name="Alkmaar St Laurens",
        producer="Sonus Paradisi",
        created_by=user,
    )
    rec = Recording.objects.create(
        uploader=user,
        title="Toccata in F Major BWV 540",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    rec.sample_sets.add(ss)

    standalone_topic = ForumTopic.objects.create(
        category=cats["general-organ-music-talk"],
        title="General Pedal Technique",
        author=user,
    )
    create_forum_post(standalone_topic, user, "Opening post for standalone thread.")

    rec_topic = ForumTopic.objects.create(
        category=cats["concert-hall-discussions"],
        title=rec.title,
        author=user,
        recording=rec,
    )
    create_forum_post(rec_topic, user, "Wonderful pedal articulation!")

    ss_topic = ForumTopic.objects.create(
        category=cats["organ-sample-sets"],
        title=ss.name,
        author=user,
        sample_set=ss,
    )
    create_forum_post(ss_topic, user, "Love the Schnitger principals.")

    client.force_login(user)
    for url in [
        standalone_topic.get_absolute_url(),
        rec.get_absolute_url(),
        ss.get_absolute_url(),
    ]:
        resp = client.get(url)
        assert resp.status_code == 200
        html = resp.content.decode("utf-8")
        assert "vpo-forum-section" in html
        assert "{#" not in html
        assert "Reusable nested forum discussion thread component" not in html


# =============================================================================
# 4a. Optional Email Verification
# =============================================================================


@pytest.mark.django_db
def test_optional_email_verification_lifecycle(client, user_factory, site_config):
    """Registration logs user in immediately, sends verification email, token verifies once,
    expired/reused tokens fail cleanly, and resend invalidates prior tokens.
    """
    mail.outbox.clear()
    reg_resp = client.post(
        reverse("accounts:register"),
        data={
            "username": "new_organist",
            "email": "new.organist@example.org",
            "password": "OrgelKunst!2026",
            "password_confirm": "OrgelKunst!2026",
            "website_url": "",
            "_form_token": make_form_timing_token(10.0),
            "altcha": solve_altcha_challenge(),
        },
    )
    assert reg_resp.status_code == 302

    user = User.objects.get(username="new_organist")
    assert user.email_verified is False
    assert user.email_verified_at is None
    # Logged in immediately — not blocked by unverified email
    assert client.session.get("_auth_user_id") == str(user.pk)
    assert client.get(reverse("accounts:security_settings")).status_code == 200

    # Verification email sent to outbox
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["new.organist@example.org"]
    match_1 = re.search(r"/accounts/verify-email/([^/\s]+)/", mail.outbox[0].body)
    assert match_1 is not None
    token_1 = match_1.group(1)

    # Requesting a fresh verification email invalidates token_1
    resend_resp = client.post(reverse("accounts:send_verification_email"))
    assert resend_resp.status_code == 302
    assert len(mail.outbox) == 2
    match_2 = re.search(r"/accounts/verify-email/([^/\s]+)/", mail.outbox[1].body)
    assert match_2 is not None
    token_2 = match_2.group(1)
    assert token_2 != token_1

    # Old invalidated token_1 fails cleanly
    old_resp = client.get(reverse("accounts:verify_email", kwargs={"token": token_1}))
    assert old_resp.status_code == 302
    user.refresh_from_db()
    assert user.email_verified is False

    # Valid fresh token_2 verifies email and sets timestamp
    ok_resp = client.get(reverse("accounts:verify_email", kwargs={"token": token_2}))
    assert ok_resp.status_code == 302
    user.refresh_from_db()
    assert user.email_verified is True
    assert user.email_verified_at is not None

    # Reusing an already-consumed token handles cleanly (redirect, no 500)
    reuse_resp = client.get(reverse("accounts:verify_email", kwargs={"token": token_2}))
    assert reuse_resp.status_code == 302

    # Expired token on an unverified user fails cleanly
    other_user = user_factory(username="expired_tok_user", email="expired@example.org")
    client.force_login(other_user)
    mail.outbox.clear()
    client.post(reverse("accounts:send_verification_email"))
    assert len(mail.outbox) == 1
    exp_match = re.search(r"/accounts/verify-email/([^/\s]+)/", mail.outbox[0].body)
    assert exp_match is not None
    exp_token = exp_match.group(1)

    EmailVerificationToken.objects.filter(user=other_user).update(
        expires_at=timezone.now() - timedelta(minutes=5)
    )
    exp_resp = client.get(reverse("accounts:verify_email", kwargs={"token": exp_token}))
    assert exp_resp.status_code == 302
    other_user.refresh_from_db()
    assert other_user.email_verified is False
    assert other_user.email_verified_at is None

    # Bogus/reused token on unverified user also fails cleanly
    assert (
        client.get(reverse("accounts:verify_email", kwargs={"token": "not-a-real-token"})).status_code
        == 302
    )
    other_user.refresh_from_db()
    assert other_user.email_verified is False


# =============================================================================
# 4b. TOTP 2FA + Recovery Codes
# =============================================================================


@pytest.mark.django_db
def test_totp_2fa_setup_login_replay_guard_recovery_and_disable(
    client, user_factory, site_config, monkeypatch
):
    """Full TOTP 2FA flow: setup with local SVG QR, confirm + 10 recovery codes, login
    2FA gate, invalid rejection, valid TOTP login, replay rejection, single-use recovery
    codes, and re-authenticated disable.
    """
    password = "OrgelKunst!2026"
    user = user_factory(username="totp_organist", password=password)
    client.force_login(user)

    # 1. Start TOTP setup -> local data:image/svg+xml QR code + plaintext secret
    start_resp = client.post(reverse("accounts:totp_setup"), data={"action": "start"})
    assert start_resp.status_code == 302
    sec_resp = client.get(reverse("accounts:security_settings"))
    assert sec_resp.status_code == 200
    secret = sec_resp.context["pending_totp_secret"]
    qr_uri = sec_resp.context["pending_totp_qr_uri"]
    assert secret
    assert qr_uri.startswith("data:image/svg+xml")
    assert qr_uri in sec_resp.content.decode("utf-8")

    # Pin time for deterministic TOTP timesteps
    base_ts = 1_760_000_000.0
    monkeypatch.setattr("apps.accounts.auth_services.time.time", lambda: base_ts)

    # 2. Confirm TOTP setup -> enables 2FA and produces 10 recovery codes
    confirm_code = pyotp.TOTP(secret).at(base_ts)
    confirm_resp = client.post(
        reverse("accounts:totp_setup"),
        data={"action": "confirm", "code": confirm_code},
    )
    assert confirm_resp.status_code == 302
    user.refresh_from_db()
    assert user.has_totp_2fa is True

    sec_after = client.get(reverse("accounts:security_settings"))
    recovery_codes = sec_after.context["fresh_recovery_codes"]
    assert isinstance(recovery_codes, list)
    assert len(recovery_codes) == 10
    assert UserRecoveryCode.objects.filter(user=user, used_at__isnull=True).count() == 10

    # 3. Log out and sign in with username+password -> redirects to login_2fa WITHOUT logging in
    client.logout()
    login_resp = client.post(
        reverse("accounts:login"),
        data={"identifier": user.username, "password": password},
    )
    assert login_resp.status_code == 302
    assert login_resp.url == reverse("accounts:login_2fa")
    assert "_auth_user_id" not in client.session
    assert client.session.get("_pending_2fa", {}).get("user_id") == str(user.pk)

    # 4. Invalid code is rejected
    bad_2fa = client.post(reverse("accounts:login_2fa"), data={"code": "000000"})
    assert bad_2fa.status_code == 200
    assert "_auth_user_id" not in client.session

    # 5. Valid TOTP code in next 30-second timestep logs user in
    next_ts = base_ts + 35.0
    monkeypatch.setattr("apps.accounts.auth_services.time.time", lambda: next_ts)
    valid_totp_code = pyotp.TOTP(secret).at(next_ts)
    ok_2fa = client.post(reverse("accounts:login_2fa"), data={"code": valid_totp_code})
    assert ok_2fa.status_code == 302
    assert client.session.get("_auth_user_id") == str(user.pk)

    # 6. Replay guard: replaying the EXACT same TOTP code in the same timestep fails
    client.logout()
    login_again = client.post(
        reverse("accounts:login"),
        data={"identifier": user.username, "password": password},
    )
    assert login_again.status_code == 302
    assert login_again.url == reverse("accounts:login_2fa")

    replay_resp = client.post(reverse("accounts:login_2fa"), data={"code": valid_totp_code})
    assert replay_resp.status_code == 200
    assert "_auth_user_id" not in client.session
    assert "already used" in replay_resp.content.decode("utf-8").lower()

    # 7. Valid single-use recovery code logs in once, then fails on reuse
    rc_first = recovery_codes[0]
    rc_ok = client.post(reverse("accounts:login_2fa"), data={"code": rc_first})
    assert rc_ok.status_code == 302
    assert client.session.get("_auth_user_id") == str(user.pk)
    assert UserRecoveryCode.objects.filter(user=user, used_at__isnull=True).count() == 9

    client.logout()
    client.post(
        reverse("accounts:login"),
        data={"identifier": user.username, "password": password},
    )
    rc_reuse = client.post(reverse("accounts:login_2fa"), data={"code": rc_first})
    assert rc_reuse.status_code == 200
    assert "_auth_user_id" not in client.session

    # Complete login with a fresh TOTP step so we can test totp_disable
    third_ts = base_ts + 70.0
    monkeypatch.setattr("apps.accounts.auth_services.time.time", lambda: third_ts)
    assert (
        client.post(
            reverse("accounts:login_2fa"),
            data={"code": pyotp.TOTP(secret).at(third_ts)},
        ).status_code
        == 302
    )
    assert client.session.get("_auth_user_id") == str(user.pk)

    # 8. totp_disable rejects missing/wrong credentials and succeeds with valid password or TOTP
    disable_url = reverse("accounts:totp_disable")
    client.post(disable_url, data={"current_password": "WrongPassword!999"})
    user.refresh_from_db()
    assert user.has_totp_2fa is True

    client.post(disable_url, data={"current_password": password})
    user.refresh_from_db()
    assert user.has_totp_2fa is False
    assert not UserTOTPDevice.objects.filter(user=user).exists()
    assert not UserRecoveryCode.objects.filter(user=user).exists()

    # Also verify disabling via valid TOTP code (for passwordless/OAuth users)
    client.post(reverse("accounts:totp_setup"), data={"action": "start"})
    secret2 = client.get(reverse("accounts:security_settings")).context["pending_totp_secret"]
    t4 = base_ts + 105.0
    monkeypatch.setattr("apps.accounts.auth_services.time.time", lambda: t4)
    client.post(
        reverse("accounts:totp_setup"),
        data={"action": "confirm", "code": pyotp.TOTP(secret2).at(t4)},
    )
    user.refresh_from_db()
    assert user.has_totp_2fa is True

    t5 = base_ts + 140.0
    monkeypatch.setattr("apps.accounts.auth_services.time.time", lambda: t5)
    client.post(disable_url, data={"totp_code": pyotp.TOTP(secret2).at(t5)})
    user.refresh_from_db()
    assert user.has_totp_2fa is False


# =============================================================================
# 4c. Passkeys (WebAuthn)
# =============================================================================


@pytest.mark.django_db
def test_passkey_registration_login_account_guards_and_lockout_protection(
    client, user_factory, site_config
):
    """Test WebAuthn passkey registration, sign-in with sign_count increment, banned/deleted
    rejection, and anti-lockout guard on passkey deletion.
    """
    user = user_factory(username="passkey_organist")
    client.force_login(user)

    # 1. Registration options -> JSON + session challenge
    reg_opts_resp = client.post(
        reverse("accounts:passkey_register_options"),
        data="{}",
        content_type="application/json",
    )
    assert reg_opts_resp.status_code == 200
    reg_opts = reg_opts_resp.json()
    assert "challenge" in reg_opts
    assert reg_opts["user"]["name"] == user.username
    assert client.session.get("_webauthn_reg", {}).get("challenge")

    # 2. Registration verify (mock webauthn.verify_registration_response) -> creates UserPasskey
    raw_cred_id = b"test-passkey-credential-id-0001"
    raw_pub_key = b"test-cose-public-key-bytes-0001"
    cred_id_b64 = bytes_to_base64url(raw_cred_id)

    mock_reg_result = SimpleNamespace(
        credential_id=raw_cred_id,
        credential_public_key=raw_pub_key,
        sign_count=1,
        aaguid="00000000-0000-0000-0000-000000000001",
        credential_backed_up=True,
    )
    with patch(
        "apps.accounts.auth_services.webauthn.verify_registration_response",
        return_value=mock_reg_result,
    ) as mock_verify_reg:
        reg_verify_resp = client.post(
            reverse("accounts:passkey_register_verify"),
            data=json.dumps(
                {
                    "name": "MacBook Touch ID",
                    "credential": {
                        "id": cred_id_b64,
                        "rawId": cred_id_b64,
                        "type": "public-key",
                        "response": {"transports": ["internal"]},
                    },
                }
            ),
            content_type="application/json",
        )
    assert reg_verify_resp.status_code == 200
    assert reg_verify_resp.json()["ok"] is True
    assert mock_verify_reg.called

    passkey = UserPasskey.objects.get(user=user, credential_id=cred_id_b64)
    assert passkey.name == "MacBook Touch ID"
    assert passkey.sign_count == 1
    assert passkey.transports == ["internal"]

    # 3. Passkey login options & verify -> logs in active user & increments sign_count
    client.logout()
    login_opts_resp = client.post(
        reverse("accounts:passkey_login_options"),
        data=json.dumps({"identifier": user.username}),
        content_type="application/json",
    )
    assert login_opts_resp.status_code == 200
    login_opts = login_opts_resp.json()
    assert "challenge" in login_opts
    assert client.session.get("_webauthn_auth", {}).get("challenge")

    mock_auth_result = SimpleNamespace(new_sign_count=5, credential_backed_up=True)
    with patch(
        "apps.accounts.auth_services.webauthn.verify_authentication_response",
        return_value=mock_auth_result,
    ) as mock_verify_auth:
        login_verify_resp = client.post(
            reverse("accounts:passkey_login_verify"),
            data=json.dumps({"credential": {"id": cred_id_b64, "type": "public-key"}}),
            content_type="application/json",
        )
    assert login_verify_resp.status_code == 200
    assert login_verify_resp.json()["ok"] is True
    assert mock_verify_auth.called
    assert client.session.get("_auth_user_id") == str(user.pk)

    passkey.refresh_from_db()
    assert passkey.sign_count == 5
    assert passkey.last_used_at is not None

    # 4. Banned user is rejected (403) and not authenticated
    client.logout()
    user.is_banned = True
    user.save()
    client.post(
        reverse("accounts:passkey_login_options"),
        data="{}",
        content_type="application/json",
    )
    with patch(
        "apps.accounts.auth_services.webauthn.verify_authentication_response",
        return_value=SimpleNamespace(new_sign_count=6, credential_backed_up=True),
    ):
        banned_resp = client.post(
            reverse("accounts:passkey_login_verify"),
            data=json.dumps({"credential": {"id": cred_id_b64, "type": "public-key"}}),
            content_type="application/json",
        )
    assert banned_resp.status_code == 403
    assert "_auth_user_id" not in client.session

    # 5. Soft-deleted user is rejected (403) and not authenticated
    user.is_banned = False
    user.is_active = True
    user.deleted_at = timezone.now()
    user.save()
    client.post(
        reverse("accounts:passkey_login_options"),
        data="{}",
        content_type="application/json",
    )
    with patch(
        "apps.accounts.auth_services.webauthn.verify_authentication_response",
        return_value=SimpleNamespace(new_sign_count=7, credential_backed_up=True),
    ):
        deleted_resp = client.post(
            reverse("accounts:passkey_login_verify"),
            data=json.dumps({"credential": {"id": cred_id_b64, "type": "public-key"}}),
            content_type="application/json",
        )
    assert deleted_resp.status_code == 403
    assert "_auth_user_id" not in client.session

    # 6. Anti-lockout guard: cannot delete the ONLY auth method when password is unusable and no OAuth
    pwless_user = user_factory(username="pwless_passkey_user")
    pwless_user.set_unusable_password()
    pwless_user.save(update_fields=["password"])
    only_pk = UserPasskey.objects.create(
        user=pwless_user,
        name="Only Key",
        credential_id=bytes_to_base64url(b"only-key-cred-id"),
        public_key=bytes_to_base64url(b"only-key-pub-key"),
    )

    client.force_login(pwless_user)
    del_blocked = client.post(reverse("accounts:passkey_delete", kwargs={"pk": only_pk.pk}))
    assert del_blocked.status_code == 302
    assert UserPasskey.objects.filter(pk=only_pk.pk).exists()

    # Once user has a usable password (or another auth method), deletion succeeds
    pwless_user.set_password("NewPassword!2026")
    pwless_user.save(update_fields=["password"])
    client.force_login(pwless_user)
    del_ok = client.post(reverse("accounts:passkey_delete", kwargs={"pk": only_pk.pk}))
    assert del_ok.status_code == 302
    assert not UserPasskey.objects.filter(pk=only_pk.pk).exists()


# =============================================================================
# 4d. OAuth 2.0 + PKCE (S256)
# =============================================================================


@pytest.mark.django_db
@override_settings(
    OAUTH_GOOGLE_CLIENT_ID="test-google-client-id",
    OAUTH_GOOGLE_CLIENT_SECRET="test-google-client-secret",
    OAUTH_GITHUB_CLIENT_ID="test-gh-client-id",
    OAUTH_GITHUB_CLIENT_SECRET="test-gh-client-secret",
)
def test_oauth_pkce_state_creation_takeover_guard_2fa_and_disconnect(
    client, user_factory, site_config
):
    """Test OAuth 2.0 + PKCE redirect, state mismatch rejection, user creation &
    registration_mode=closed, unverified email anti-takeover guard, TOTP 2FA gate on
    OAuth login, and link/disconnect with anti-lockout guard.
    """
    start_url = reverse("accounts:oauth_start", kwargs={"provider": "google"})
    cb_url = reverse("accounts:oauth_callback", kwargs={"provider": "google"})

    # 1. Start redirects to Google with state and code_challenge_method=S256
    start_resp = client.get(start_url)
    assert start_resp.status_code == 302
    parsed = urlparse(start_resp.url)
    qs = parse_qs(parsed.query)
    assert parsed.netloc == "accounts.google.com"
    assert qs["code_challenge_method"] == ["S256"]
    assert qs.get("code_challenge")
    state = qs["state"][0]
    assert client.session.get("_oauth_state", {}).get("state") == state

    # 2. Mismatched state is rejected without calling token exchange
    with patch("apps.accounts.views.exchange_oauth_code_and_fetch_profile") as mock_exch:
        bad_state_resp = client.get(cb_url, data={"state": "wrong-state", "code": "abc"})
    assert bad_state_resp.status_code == 302
    assert not mock_exch.called
    assert "_auth_user_id" not in client.session

    # 3. Respects registration_mode="closed"
    site_config.registration_mode = "closed"
    site_config.save(update_fields=["registration_mode"])

    s_closed = client.get(start_url)
    state_closed = parse_qs(urlparse(s_closed.url).query)["state"][0]
    with patch(
        "apps.accounts.views.exchange_oauth_code_and_fetch_profile",
        return_value={
            "provider_uid": "google-uid-closed",
            "email": "closed.signup@example.org",
            "email_verified": True,
            "display_name": "Closed Signup",
            "username_hint": "closed_signup",
            "raw": {},
        },
    ):
        cb_closed = client.get(cb_url, data={"state": state_closed, "code": "code-closed"})
    assert cb_closed.status_code == 302
    assert "_auth_user_id" not in client.session
    assert not User.objects.filter(email="closed.signup@example.org").exists()

    # Re-open registration
    site_config.registration_mode = "open"
    site_config.save(update_fields=["registration_mode"])

    # 4. Creates new user & SocialAccount, sets email_verified=True when provider verified email
    s_new = client.get(start_url)
    state_new = parse_qs(urlparse(s_new.url).query)["state"][0]
    with patch(
        "apps.accounts.views.exchange_oauth_code_and_fetch_profile",
        return_value={
            "provider_uid": "google-uid-1001",
            "email": "claire.oauth@example.org",
            "email_verified": True,
            "display_name": "Claire Organist",
            "username_hint": "claire_oauth",
            "raw": {"sub": "google-uid-1001"},
        },
    ):
        cb_new = client.get(cb_url, data={"state": state_new, "code": "code-new"})
    assert cb_new.status_code == 302
    oauth_user = User.objects.get(email="claire.oauth@example.org")
    assert oauth_user.email_verified is True
    assert oauth_user.email_verified_at is not None
    assert not oauth_user.has_usable_password()
    assert client.session.get("_auth_user_id") == str(oauth_user.pk)
    social = SocialAccount.objects.get(
        user=oauth_user, provider="google", provider_uid="google-uid-1001"
    )

    # Blocked from disconnecting their ONLY login method
    disc_blocked = client.post(
        reverse("accounts:oauth_disconnect", kwargs={"pk": social.pk})
    )
    assert disc_blocked.status_code == 302
    assert SocialAccount.objects.filter(pk=social.pk).exists()

    # 5. Anti-account-takeover guard: refuses silent auto-link if existing local user's email is unverified
    client.logout()
    unverified_local = user_factory(
        username="victim_local",
        email="victim@example.org",
        email_verified=False,
    )
    s_takeover = client.get(start_url)
    state_takeover = parse_qs(urlparse(s_takeover.url).query)["state"][0]
    with patch(
        "apps.accounts.views.exchange_oauth_code_and_fetch_profile",
        return_value={
            "provider_uid": "google-uid-attacker",
            "email": "victim@example.org",
            "email_verified": True,
            "display_name": "Attacker",
            "username_hint": "victim_local",
            "raw": {},
        },
    ):
        cb_takeover = client.get(cb_url, data={"state": state_takeover, "code": "code-att"})
    assert cb_takeover.status_code == 302
    assert "_auth_user_id" not in client.session
    assert not SocialAccount.objects.filter(user=unverified_local).exists()

    # 6. OAuth login for a user with TOTP 2FA enabled routes through accounts:login_2fa BEFORE auth
    totp_secret = pyotp.random_base32()
    from apps.accounts.auth_services import encrypt_totp_secret

    UserTOTPDevice.objects.create(
        user=oauth_user,
        secret_encrypted=encrypt_totp_secret(totp_secret),
        is_confirmed=True,
        confirmed_at=timezone.now(),
    )
    s_2fa = client.get(start_url)
    state_2fa = parse_qs(urlparse(s_2fa.url).query)["state"][0]
    with patch(
        "apps.accounts.views.exchange_oauth_code_and_fetch_profile",
        return_value={
            "provider_uid": "google-uid-1001",
            "email": "claire.oauth@example.org",
            "email_verified": True,
            "display_name": "Claire Organist",
            "username_hint": "claire_oauth",
            "raw": {},
        },
    ):
        cb_2fa = client.get(cb_url, data={"state": state_2fa, "code": "code-2fa"})
    assert cb_2fa.status_code == 302
    assert cb_2fa.url == reverse("accounts:login_2fa")
    assert "_auth_user_id" not in client.session
    assert client.session.get("_pending_2fa", {}).get("user_id") == str(oauth_user.pk)

    # Completing 2FA finishes the OAuth login
    finish_2fa = client.post(
        reverse("accounts:login_2fa"),
        data={"code": pyotp.TOTP(totp_secret).now()},
    )
    assert finish_2fa.status_code == 302
    assert client.session.get("_auth_user_id") == str(oauth_user.pk)

    # 7. Authenticated user with usable password can link & disconnect a SocialAccount
    local_user = user_factory(username="linkable_user", email="linkable@example.org")
    client.force_login(local_user)
    gh_start_url = reverse("accounts:oauth_start", kwargs={"provider": "github"})
    gh_cb_url = reverse("accounts:oauth_callback", kwargs={"provider": "github"})

    # Authenticated OAuth linking must enforce POST (returns 405 on GET to prevent login/link CSRF)
    assert client.get(gh_start_url).status_code == 405
    s_link = client.post(gh_start_url)
    assert s_link.status_code == 302
    state_link = parse_qs(urlparse(s_link.url).query)["state"][0]
    with patch(
        "apps.accounts.views.exchange_oauth_code_and_fetch_profile",
        return_value={
            "provider_uid": "gh-uid-9999",
            "email": "linkable@example.org",
            "email_verified": True,
            "display_name": "Linkable GH",
            "username_hint": "linkable_gh",
            "raw": {},
        },
    ):
        cb_link = client.get(gh_cb_url, data={"state": state_link, "code": "code-link"})
    assert cb_link.status_code == 302
    assert cb_link.url == reverse("accounts:security_settings")
    linked_social = SocialAccount.objects.get(
        user=local_user, provider="github", provider_uid="gh-uid-9999"
    )

    disc_ok = client.post(
        reverse("accounts:oauth_disconnect", kwargs={"pk": linked_social.pk})
    )
    assert disc_ok.status_code == 302
    assert not SocialAccount.objects.filter(pk=linked_social.pk).exists()


# =============================================================================
# 4e. check_production_safety updates (WebAuthn, Email, OAuth)
# =============================================================================


@pytest.mark.django_db
def test_check_production_safety_webauthn_checks(tmp_path):
    """WEBAUTHN_RP_ID='localhost' or WEBAUTHN_ORIGIN='http://...' FAIL when DEBUG=False;
    hardened production settings pass cleanly.
    """
    known_hosts = tmp_path / "storagebox_known_hosts"
    known_hosts.write_text("[u12345.your-storagebox.de]:23 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA\n")
    backup_heartbeat = tmp_path / "db_backup_heartbeat.json"
    backup_heartbeat.write_text(
        json.dumps(
            {
                "status": "ok",
                "timestamp_utc": timezone.now().isoformat(),
                "backup_tool": "borg",
            }
        ),
        encoding="utf-8",
    )

    base_prod_settings = dict(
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
        DB_BACKUP_TARGET="ssh://u12345-sub1@u12345-sub1.your-storagebox.de:23/./borg-repo",
        RESTIC_REPOSITORY="",
        BORG_REPO="",
        DB_BACKUP_HEARTBEAT_PATH=str(backup_heartbeat),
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

    # 1. Hardened prod settings PASS cleanly (0 FAILs)
    out_pass = io.StringIO()
    with override_settings(**base_prod_settings):
        call_command("check_production_safety", "--json", stdout=out_pass)
    pass_report = json.loads(out_pass.getvalue())
    assert pass_report["ok"] is True
    assert pass_report["summary"]["fail"] == 0
    pass_checks = {c["id"]: c for c in pass_report["checks"]}
    assert pass_checks["webauthn_config"]["status"] == "PASS"
    assert pass_checks["email_backend"]["status"] == "PASS"
    assert pass_checks["oauth_config"]["status"] == "PASS"

    # 2. WEBAUTHN_RP_ID="localhost" causes FAIL when DEBUG=False
    out_local_rp = io.StringIO()
    with override_settings(**{**base_prod_settings, "WEBAUTHN_RP_ID": "localhost"}):
        with pytest.raises(SystemExit) as exc_rp:
            call_command("check_production_safety", "--json", stdout=out_local_rp)
        assert exc_rp.value.code == 1
    rp_report = json.loads(out_local_rp.getvalue())
    rp_checks = {c["id"]: c for c in rp_report["checks"]}
    assert rp_report["ok"] is False
    assert rp_checks["webauthn_config"]["status"] == "FAIL"

    # 3. WEBAUTHN_ORIGIN="http://..." causes FAIL when DEBUG=False
    out_http_origin = io.StringIO()
    with override_settings(
        **{**base_prod_settings, "WEBAUTHN_ORIGIN": "http://organ.example.org"}
    ):
        with pytest.raises(SystemExit) as exc_origin:
            call_command("check_production_safety", "--json", stdout=out_http_origin)
        assert exc_origin.value.code == 1
    origin_report = json.loads(out_http_origin.getvalue())
    origin_checks = {c["id"]: c for c in origin_report["checks"]}
    assert origin_report["ok"] is False
    assert origin_checks["webauthn_config"]["status"] == "FAIL"
