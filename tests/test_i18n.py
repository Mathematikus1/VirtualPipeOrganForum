"""Tests for multi-language (i18n) support, user preference persistence, and English fallback."""
from __future__ import annotations

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import translation

pytestmark = pytest.mark.django_db


def test_defaults_to_english_when_no_preference_even_with_accept_language(client):
    """When a visitor has no saved preference or cookie, default strictly to English."""
    resp = client.get("/", HTTP_ACCEPT_LANGUAGE="de-DE,de;q=0.9,fr;q=0.8")
    assert resp.status_code == 200
    assert resp["Content-Language"] == "en"
    html = resp.content.decode("utf-8")
    assert '<html lang="en">' in html
    assert "Concert Hall" in html
    assert "Konzertsaal" not in html


@pytest.mark.parametrize(
    "lang_code,expected_nav_label",
    [
        ("en", "Concert Hall"),
        ("de", "Konzertsaal"),
        ("fr", "Salle de concert"),
        ("nl", "Concertzaal"),
        ("pl", "Sala koncertowa"),
    ],
)
def test_guest_language_switcher_sets_cookie_and_renders_translated_ui(
    client, lang_code, expected_nav_label
):
    resp = client.post(
        reverse("core:set_language"),
        {"language": lang_code, "next": "/"},
    )
    assert resp.status_code == 302
    assert resp.cookies[settings.LANGUAGE_COOKIE_NAME].value == lang_code

    home = client.get("/")
    assert home.status_code == 200
    assert home["Content-Language"] == lang_code
    html = home.content.decode("utf-8")
    assert f'<html lang="{lang_code}">' in html
    assert expected_nav_label in html


def test_logged_in_user_language_persists_in_profile_and_overrides_cookie(client, user_factory):
    user = user_factory(username="polyglot_organist", trust_level=1)
    client.force_login(user)

    # Set French via navbar switcher -> persisted on user model
    resp = client.post(
        reverse("core:set_language"),
        {"language": "fr", "next": "/forum/"},
    )
    assert resp.status_code == 302
    user.refresh_from_db()
    assert user.preferred_language == "fr"

    # Even if cookie says German, logged-in user's saved preference wins
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "de"
    forum = client.get("/forum/")
    assert forum.status_code == 200
    assert forum["Content-Language"] == "fr"
    assert "Salle de concert" in forum.content.decode("utf-8")

    # Switching via profile settings form persists German
    edit_resp = client.post(
        reverse("accounts:profile_edit"),
        {
            "first_name": "Claire",
            "last_name": "Organist",
            "preferred_language": "de",
            "location": "Leipzig",
            "bio": "",
            "vpo_setup": "",
            "website_url": "",
            "youtube_url": "",
            "profile_public_to_logged_in": "on",
        },
    )
    assert edit_resp.status_code == 302
    user.refresh_from_db()
    assert user.preferred_language == "de"

    profile = client.get(reverse("accounts:profile", kwargs={"username": user.username}))
    assert profile.status_code == 200
    assert profile["Content-Language"] == "de"
    body = profile.content.decode("utf-8")
    assert "Konzertsaal" in body
    assert "Speicherkontingent" in body


def test_invalid_language_and_untranslated_strings_fall_back_to_english(client):
    resp = client.post(
        reverse("core:set_language"),
        {"language": "xx-invalid", "next": "/"},
    )
    assert resp.status_code == 302
    assert resp.cookies[settings.LANGUAGE_COOKIE_NAME].value == "en"

    with translation.override("de"):
        assert translation.gettext("Concert Hall") == "Konzertsaal"
        # Any string absent from a language catalog falls back cleanly to English
        assert (
            translation.gettext("Untranslated Future String Example")
            == "Untranslated Future String Example"
        )


@pytest.mark.parametrize("lang_code", ["en", "de", "fr", "nl", "pl"])
def test_major_pages_render_without_format_errors_in_every_language(
    client, user_factory, lang_code
):
    user = user_factory(username=f"user_{lang_code}", trust_level=1, preferred_language=lang_code)
    client.force_login(user)

    routes = [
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
        reverse("accounts:profile", kwargs={"username": user.username}),
        reverse("accounts:profile_edit"),
    ]
    for route in routes:
        resp = client.get(route)
        assert resp.status_code == 200, f"Failed {route} in {lang_code}: {resp.status_code}"
        assert resp["Content-Language"] == lang_code
