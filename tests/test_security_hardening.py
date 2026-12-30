"""Comprehensive security hardening regression test suite."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import secrets
import time
from pathlib import Path

import pytest
from django.contrib.auth import authenticate, get_user_model
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.catalog.models import SampleSet
from apps.core.antispam import (
    _altcha_hmac_key,
    get_client_ip,
    verify_altcha_payload,
)
from apps.core.image_utils import validate_and_sanitize_image
from apps.core.markdown_utils import render_markdown, strip_external_links_if_tl0
from apps.core.middleware import EnforceActiveAccountMiddleware
from apps.core.models import AuditLog, SiteConfig, UsedAltchaChallenge
from apps.forum.models import ForumCategory, ForumTopic
from apps.importer.models import ImportToken
from apps.media_pipeline.ffmpeg_processor import InvalidAudioError, probe_audio
from apps.media_pipeline.models import MediaAsset
from apps.media_pipeline.storage import LocalStorage, SFTPColdArchive, StorageError
from apps.media_pipeline.worker import _safe_raw_suffix
from apps.recordings.models import Playlist, PlaylistItem, Recital, Recording
from tests.conftest import make_form_timing_token, solve_altcha_challenge

User = get_user_model()


def _make_pillow_image_bytes(
    fmt: str = "JPEG",
    size: tuple[int, int] = (32, 32),
    with_exif: bool = False,
) -> bytes:
    img = Image.new("RGB", size, color=(120, 45, 200))
    buf = io.BytesIO()
    save_kwargs: dict[str, object] = {}
    if with_exif and fmt.upper() == "JPEG":
        exif = img.getexif()
        exif[0x010E] = "SecretCameraLocation"  # ImageDescription
        exif[0x9286] = b"ASCII\x00\x00\x00SecretGPSComment"  # UserComment
        save_kwargs["exif"] = exif.tobytes()
    img.save(buf, format=fmt, **save_kwargs)
    return buf.getvalue()


def _attach_session(request):
    middleware = SessionMiddleware(lambda req: HttpResponse("ok"))
    middleware.process_request(request)
    request.session.save()
    return request


# =============================================================================
# 1. Banned & Soft-Deleted Session Enforcement
# =============================================================================


@pytest.mark.django_db
def test_banned_user_forces_inactive_kills_session_and_blocks_relogin(client, user_factory):
    password = "StrongOrganPassword!2026"
    user = user_factory(username="banned_organist", password=password, trust_level=1)
    client.force_login(user)

    # Active session works before ban
    profile_edit_url = reverse("accounts:profile_edit")
    resp_ok = client.get(profile_edit_url)
    assert resp_ok.status_code == 200

    # Banning forces is_active=False
    user.is_banned = True
    user.save()
    user.refresh_from_db()
    assert user.is_active is False

    # Next HTML request on existing session redirects to login and flushes session
    resp_after_ban = client.get(profile_edit_url)
    assert resp_after_ban.status_code == 302
    assert "/accounts/login/" in resp_after_ban["Location"]
    assert "_auth_user_id" not in client.session

    # An existing banned session making an AJAX/JSON request receives 403 JSON & gets flushed
    user2 = user_factory(username="banned_ajax_organist", password=password, trust_level=1)
    client.force_login(user2)
    user2.is_banned = True
    user2.save()
    ajax_client_resp = client.get(
        profile_edit_url,
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        HTTP_ACCEPT="application/json",
    )
    assert ajax_client_resp.status_code == 403
    assert ajax_client_resp.json()["ok"] is False
    assert "_auth_user_id" not in client.session

    # ActiveNotBannedModelBackend blocks re-authentication
    assert authenticate(username=user.username, password=password) is None
    login_resp = client.post(
        "/accounts/login/",
        data={"identifier": user.username, "password": password},
    )
    assert login_resp.status_code == 200
    assert "_auth_user_id" not in client.session

    # Direct middleware check: HTML -> 302 redirect, AJAX/JSON -> 403 JSON
    rf = RequestFactory()
    mw = EnforceActiveAccountMiddleware(lambda req: HttpResponse("allowed"))

    html_req = _attach_session(rf.get("/upload/"))
    html_req.user = user
    html_resp = mw(html_req)
    assert html_resp.status_code == 302
    assert "/accounts/login/" in html_resp["Location"]

    ajax_req = _attach_session(
        rf.get(
            "/api/v1/test/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
    )
    ajax_req.user = user
    ajax_resp = mw(ajax_req)
    assert ajax_resp.status_code == 403
    assert json.loads(ajax_resp.content)["ok"] is False


@pytest.mark.django_db
def test_soft_deleted_user_blocks_existing_session_and_relogin(client, user_factory):
    password = "StrongOrganPassword!2026"
    user = user_factory(username="deleted_organist", password=password, trust_level=1)
    client.force_login(user)

    user.deleted_at = timezone.now()
    user.save()
    user.refresh_from_db()
    assert user.is_active is False

    resp = client.get(reverse("accounts:profile_edit"))
    assert resp.status_code == 302
    assert "/accounts/login/" in resp["Location"]

    assert authenticate(username=user.username, password=password) is None

    # EnforceActiveAccountMiddleware rejects soft-deleted user even if is_active were True
    rf = RequestFactory()
    mw = EnforceActiveAccountMiddleware(lambda req: HttpResponse("allowed"))
    req = _attach_session(rf.get("/upload/", HTTP_ACCEPT="application/json"))
    user.is_active = True  # simulate stale/bypassed flag in memory
    req.user = user
    mw_resp = mw(req)
    assert mw_resp.status_code == 403
    assert json.loads(mw_resp.content)["ok"] is False


# =============================================================================
# 2. Trusted Proxy IP Extraction & Login Brute-Force Protection
# =============================================================================


@pytest.mark.django_db
def test_get_client_ip_trusted_proxy_and_garbage_handling(user_factory):
    rf = RequestFactory()

    # TRUSTED_PROXY_COUNT=0 ignores spoofed X-Forwarded-For and uses REMOTE_ADDR
    with override_settings(TRUSTED_PROXY_COUNT=0):
        req = rf.get(
            "/",
            REMOTE_ADDR="198.51.100.10",
            HTTP_X_FORWARDED_FOR="203.0.113.99, 10.0.0.1",
        )
        assert get_client_ip(req) == "198.51.100.10"

    # TRUSTED_PROXY_COUNT=1 picks the rightmost untrusted hop added by the single trusted proxy
    with override_settings(TRUSTED_PROXY_COUNT=1):
        req_single = rf.get(
            "/",
            REMOTE_ADDR="10.0.0.1",
            HTTP_X_FORWARDED_FOR="198.51.100.5, 203.0.113.42",
        )
        assert get_client_ip(req_single) == "203.0.113.42"

    # TRUSTED_PROXY_COUNT=2 picks the entry before 2 trusted proxies ("spoof, real, proxy1")
    with override_settings(TRUSTED_PROXY_COUNT=2):
        req_double = rf.get(
            "/",
            REMOTE_ADDR="10.0.0.2",
            HTTP_X_FORWARDED_FOR="198.51.100.5, 203.0.113.42, 10.0.0.1",
        )
        assert get_client_ip(req_double) == "203.0.113.42"

    # Invalid / garbage IP headers return "" and never crash AuditLog.record(...)
    actor = user_factory(username="ip_audit_actor")
    with override_settings(TRUSTED_PROXY_COUNT=1):
        bad_req = rf.get(
            "/",
            REMOTE_ADDR="not-an-ip",
            HTTP_X_FORWARDED_FOR="garbage<script>, totally_invalid_ip",
        )
        assert get_client_ip(bad_req) == ""
        entry = AuditLog.record(
            actor=actor,
            action="security.test_invalid_ip",
            target_type="user",
            target_id=str(actor.pk),
            summary="Verify malformed IP does not crash AuditLog.",
            request=bad_req,
        )
        assert entry.pk is not None
        assert entry.ip_address is None


@pytest.mark.django_db
def test_login_per_identifier_rate_limit_blocks_rotating_ips(client, user_factory):
    password = "CorrectPassword!2026"
    user = user_factory(username="brute_target", password=password)

    # 10 failed login attempts from 10 distinct rotating IPs
    for idx in range(10):
        resp = client.post(
            "/accounts/login/",
            data={"identifier": user.username, "password": "WrongPassword!999"},
            REMOTE_ADDR=f"198.51.100.{idx + 1}",
        )
        assert resp.status_code == 200
        assert "_auth_user_id" not in client.session

    # 11th attempt from a fresh IP is blocked EVEN with the correct password
    blocked_resp = client.post(
        "/accounts/login/",
        data={"identifier": user.username, "password": password},
        REMOTE_ADDR="198.51.100.99",
    )
    assert blocked_resp.status_code == 200
    assert "_auth_user_id" not in client.session
    assert b"Too many sign-in attempts" in blocked_resp.content


# =============================================================================
# 3. ALTCHA Expiration & Single-Use Replay Protection
# =============================================================================


@pytest.mark.django_db
def test_altcha_single_use_replay_and_expiration():
    payload = solve_altcha_challenge()
    assert verify_altcha_payload(payload) is True
    assert UsedAltchaChallenge.objects.count() == 1

    # Replaying the exact same solved payload must fail
    assert verify_altcha_payload(payload) is False
    assert UsedAltchaChallenge.objects.count() == 1

    # Expired ALTCHA challenge with valid HMAC signature and valid PoW solution must fail
    past_ts = int(time.time()) - 120
    salt = f"{secrets.token_hex(12)}?expires={past_ts}"
    number = 42
    challenge = hashlib.sha256(f"{salt}{number}".encode("utf-8")).hexdigest()
    signature = hmac.new(
        _altcha_hmac_key(),
        challenge.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    expired_payload = base64.b64encode(
        json.dumps(
            {
                "algorithm": "SHA-256",
                "challenge": challenge,
                "number": number,
                "salt": salt,
                "signature": signature,
            }
        ).encode("utf-8")
    ).decode("ascii")
    assert verify_altcha_payload(expired_payload) is False


# =============================================================================
# 4. Same-Origin Stored XSS & Image Sanitization
# =============================================================================


def test_validate_and_sanitize_image_rejects_malicious_and_strips_exif():
    svg_file = SimpleUploadedFile(
        "evil.svg",
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        content_type="image/svg+xml",
    )
    with pytest.raises(ValidationError):
        validate_and_sanitize_image(svg_file)

    html_as_jpg = SimpleUploadedFile(
        "cover.jpg",
        b"<html><body><script>alert('xss')</script></body></html>",
        content_type="image/jpeg",
    )
    with pytest.raises(ValidationError):
        validate_and_sanitize_image(html_as_jpg)

    corrupt_file = SimpleUploadedFile(
        "polyglot.png",
        b"\x89PNG\r\n\x1a\n<script>alert(1)</script>corrupt",
        content_type="image/png",
    )
    with pytest.raises(ValidationError):
        validate_and_sanitize_image(corrupt_file)

    # Valid JPEG with EXIF metadata -> accepted and EXIF completely stripped
    jpeg_with_exif = _make_pillow_image_bytes("JPEG", with_exif=True)
    assert b"SecretCameraLocation" in jpeg_with_exif
    clean_jpg, jpg_mime = validate_and_sanitize_image(
        SimpleUploadedFile("organ.jpg", jpeg_with_exif, content_type="image/jpeg")
    )
    assert jpg_mime == "image/jpeg"
    clean_jpg_bytes = clean_jpg.read()
    assert b"SecretCameraLocation" not in clean_jpg_bytes
    assert b"SecretGPSComment" not in clean_jpg_bytes
    with Image.open(io.BytesIO(clean_jpg_bytes)) as parsed:
        assert parsed.format == "JPEG"
        assert len(parsed.getexif()) == 0

    # Valid PNG and WEBP accepted
    for fmt, ext, expected_mime in (
        ("PNG", "png", "image/png"),
        ("WEBP", "webp", "image/webp"),
    ):
        raw = _make_pillow_image_bytes(fmt)
        sanitized, mime = validate_and_sanitize_image(
            SimpleUploadedFile(f"test.{ext}", raw, content_type=expected_mime)
        )
        assert mime == expected_mime
        with Image.open(io.BytesIO(sanitized.read())) as parsed:
            assert parsed.format == fmt


@pytest.mark.django_db
def test_api_upload_init_rejects_html_disguised_as_cover_image(client, user_factory, site_config):
    uploader = user_factory(username="cover_xss_tester", trust_level=1)
    client.force_login(uploader)

    fake_cover = SimpleUploadedFile(
        "evil_cover.jpg",
        b"<!doctype html><script>alert(document.domain)</script>",
        content_type="image/jpeg",
    )
    resp = client.post(
        "/recordings/api/upload/init/",
        data={
            "title": "Cover XSS Attempt",
            "rights_confirmed": "1",
            "audio_filename": "organ.wav",
            "audio_size_bytes": "10240",
            "_form_token": make_form_timing_token(),
            "altcha": solve_altcha_challenge(),
            "website_url": "",
            "cover_image": fake_cover,
        },
    )
    assert resp.status_code == 400
    assert resp.json()["ok"] is False
    assert Recording.objects.filter(uploader=uploader).count() == 0
    assert MediaAsset.objects.filter(role=MediaAsset.ROLE_COVER).count() == 0


@pytest.mark.django_db
def test_local_stream_view_fail_closed_headers_download_and_range(
    client,
    user_factory,
    site_config,
    isolated_storage_settings,
):
    owner = user_factory(username="stream_owner", trust_level=1)
    other = user_factory(username="stream_other", trust_level=1)
    storage = LocalStorage()

    # 1. File on disk WITHOUT a MediaAsset DB row fails closed with 404
    orphan_key = "recordings/unindexed/orphan.html"
    orphan_path = storage.resolve_path(orphan_key)
    orphan_path.parent.mkdir(parents=True, exist_ok=True)
    orphan_path.write_bytes(b"<html><script>alert(1)</script></html>")
    resp_orphan = client.get(f"/media-pipeline/stream/{orphan_key}")
    assert resp_orphan.status_code == 404

    # Create a published recording with both STREAM_OPUS and RAW assets
    rec = Recording.objects.create(
        uploader=owner,
        title="Passacaglia in C Minor",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
        allow_download=True,
    )
    opus_key = f"recordings/{rec.pk}/stream.webm"
    raw_key = f"recordings/{rec.pk}/raw.wav"
    opus_bytes = b"\x1a\x45\xdf\xa3" + b"0" * 4096
    raw_bytes = b"RIFF" + b"1" * 2048

    storage.put_stream(opus_key, io.BytesIO(opus_bytes), content_type="audio/webm")
    storage.put_stream(raw_key, io.BytesIO(raw_bytes), content_type="audio/wav")

    MediaAsset.objects.create(
        recording=rec,
        role=MediaAsset.ROLE_STREAM_OPUS,
        storage_tier=MediaAsset.TIER_HOT,
        storage_backend=MediaAsset.BACKEND_LOCAL,
        object_key=opus_key,
        mime_type="audio/webm",
        size_bytes=len(opus_bytes),
    )
    MediaAsset.objects.create(
        recording=rec,
        role=MediaAsset.ROLE_RAW,
        storage_tier=MediaAsset.TIER_HOT,
        storage_backend=MediaAsset.BACKEND_LOCAL,
        object_key=raw_key,
        mime_type="audio/wav",
        size_bytes=len(raw_bytes),
    )

    # 2. Non-owner blocked from ROLE_RAW asset
    client.force_login(other)
    raw_resp = client.get(f"/media-pipeline/stream/{raw_key}")
    assert raw_resp.status_code in (403, 404)
    assert raw_resp["Content-Security-Policy"] == "default-src 'none'; sandbox"
    assert raw_resp["X-Content-Type-Options"] == "nosniff"

    # 3. Public stream sets mandatory sandbox CSP & nosniff, ignores ?download=payload.exe
    dl_resp = client.get(f"/media-pipeline/stream/{opus_key}?download=payload.exe")
    assert dl_resp.status_code == 200
    assert dl_resp["Content-Security-Policy"] == "default-src 'none'; sandbox"
    assert dl_resp["X-Content-Type-Options"] == "nosniff"
    cd = dl_resp["Content-Disposition"]
    assert ".exe" not in cd.lower()
    assert "payload.exe" not in cd.lower()
    assert f"{rec.slug}.webm" in cd

    # 4. Oversized / malformed Range header returns 416 cleanly (never 500)
    huge_range = "bytes=0-" + ("9" * 5000)
    range_resp = client.get(f"/media-pipeline/stream/{opus_key}", HTTP_RANGE=huge_range)
    assert range_resp.status_code == 416
    assert range_resp["Content-Range"] == f"bytes */{len(opus_bytes)}"
    assert range_resp["Content-Security-Policy"] == "default-src 'none'; sandbox"
    assert range_resp["X-Content-Type-Options"] == "nosniff"

    # 5. Soft-deleted recording blocks non-owner streaming
    rec.deleted_at = timezone.now()
    rec.save(update_fields=["deleted_at"])
    deleted_resp = client.get(f"/media-pipeline/stream/{opus_key}")
    assert deleted_resp.status_code in (403, 404)
    assert deleted_resp["Content-Security-Policy"] == "default-src 'none'; sandbox"


# =============================================================================
# 5. FFmpeg & Media Pipeline Hardening
# =============================================================================


def test_probe_audio_rejects_hls_and_concat_playlists(tmp_path):
    hls_file = tmp_path / "evil.m3u8"
    hls_file.write_text(
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:10\n"
        "#EXTINF:10.0,\n"
        "http://169.254.169.254/latest/meta-data/\n"
        "#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )
    with pytest.raises(InvalidAudioError):
        probe_audio(hls_file)

    concat_file = tmp_path / "evil.txt"
    concat_file.write_text(
        "ffconcat version 1.0\n"
        "file '/etc/passwd'\n",
        encoding="utf-8",
    )
    with pytest.raises(InvalidAudioError):
        probe_audio(concat_file)


def test_safe_raw_suffix_ignores_traversal_and_unsafe_extensions():
    assert _safe_raw_suffix("recordings/abc/raw.wav") == ".wav"
    assert _safe_raw_suffix("recordings/abc/raw.FLAC") == ".flac"
    assert _safe_raw_suffix("../../etc/passwd") == ".audio"
    assert _safe_raw_suffix("recordings/abc/evil.m3u8") == ".audio"
    assert _safe_raw_suffix("recordings/abc/shell.php") == ".audio"
    assert _safe_raw_suffix("recordings/abc/no_extension") == ".audio"


def test_sftp_cold_archive_fails_closed_without_host_key_pinning():
    with override_settings(
        DEBUG=False,
        COLD_SFTP_KNOWN_HOSTS_PATH="",
        COLD_SFTP_HOST_KEY_FINGERPRINT="",
        COLD_SFTP_INSECURE_AUTO_ADD_HOST_KEYS=True,
    ):
        archive = SFTPColdArchive(
            host="archive.example.org",
            port=23,
            username="backupuser",
            password="test-password",
            known_hosts_path="",
            host_key_fingerprint="",
            insecure_auto_add=True,
        )
        with pytest.raises(StorageError, match="host key verification is required"):
            archive._connect()


# =============================================================================
# 6. Authorization, Moderation & Anti-Spam Hardening
# =============================================================================


@pytest.mark.django_db
def test_non_superuser_moderator_cannot_nuke_privileged_accounts(client, user_factory):
    mod = user_factory(
        username="mod_actor",
        role=User.ROLE_MODERATOR,
        trust_level=2,
        is_staff=False,
        is_superuser=False,
    )
    targets = [
        user_factory(username="target_super", is_superuser=True, is_staff=True, role=User.ROLE_ADMIN),
        user_factory(username="target_staff", is_staff=True, is_superuser=False),
        user_factory(username="target_admin", role=User.ROLE_ADMIN, is_superuser=False),
        user_factory(username="target_mod", role=User.ROLE_MODERATOR, is_superuser=False),
    ]
    client.force_login(mod)

    for target in targets:
        resp = client.post(
            reverse("core:moderation_nuke_user", kwargs={"user_id": str(target.pk)}),
            data={"reason": "Attempted privilege abuse"},
        )
        assert resp.status_code == 403
        target.refresh_from_db()
        assert target.is_active is True
        assert target.is_banned is False
        assert target.deleted_at is None


@pytest.mark.django_db
def test_flag_content_view_blocks_open_redirect_via_referer(client, user_factory):
    tl0_user = user_factory(username="flag_tl0", trust_level=0)
    tl1_user = user_factory(username="flag_tl1", trust_level=1)
    rec = Recording.objects.create(
        uploader=tl1_user,
        title="Flag Target",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
    )
    evil_referer = "https://evil.example/phish"

    # Error path (TL0 user lacks permission to flag)
    client.force_login(tl0_user)
    err_resp = client.post(
        "/core/flag/",
        data={"target_type": "recording", "target_id": str(rec.pk), "details": "spam"},
        HTTP_REFERER=evil_referer,
    )
    assert err_resp.status_code == 302
    assert err_resp["Location"] == "/"
    assert "evil.example" not in err_resp["Location"]

    # Success path (TL1 user flags recording)
    client.force_login(tl1_user)
    ok_resp = client.post(
        "/core/flag/",
        data={"target_type": "recording", "target_id": str(rec.pk), "details": "spam"},
        HTTP_REFERER=evil_referer,
    )
    assert ok_resp.status_code == 302
    assert ok_resp["Location"] == "/"
    assert "evil.example" not in ok_resp["Location"]


@pytest.mark.django_db
def test_strip_external_links_if_tl0_blocks_obfuscated_mailto_and_autolinks(user_factory):
    tl0 = user_factory(username="tl0_spammer", trust_level=0)
    payloads = [
        "[click here](&#104;ttps://evil.test/phish)",
        "[email me](mailto:spam@evil.test)",
        "Visit <https://evil.test/auto> or <mailto:spam@evil.test>",
        "Plain mailto:spam@evil.test link",
    ]
    for text in payloads:
        had_links, cleaned = strip_external_links_if_tl0(tl0, text)
        assert had_links is True, f"Failed to detect link in: {text!r}"
        rendered = render_markdown(cleaned)
        assert "<a" not in rendered.lower(), f"Anchor survived sanitization: {rendered!r}"


@pytest.mark.django_db
def test_api_import_playlist_blocks_other_users_unpublished_recording_idor(client, user_factory):
    victim = user_factory(username="import_victim", trust_level=1)
    attacker = user_factory(username="import_attacker", trust_level=1)

    victim_unpublished = Recording.objects.create(
        uploader=victim,
        title="Private Transcoding Draft",
        status=Recording.STATUS_PROCESSING,
        external_source="contrebombarde_legacy",
        external_source_id="legacy-secret-999",
    )

    _, raw_token = ImportToken.create_token(attacker, name="Attacker Token")
    resp = client.post(
        "/api/v1/import/playlists/",
        data=json.dumps(
            {
                "title": "Stolen Draft Playlist",
                "external_source": "contrebombarde_legacy",
                "external_source_id": "pl-1",
                "recording_external_ids": [victim_unpublished.external_source_id],
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["ok"] is True
    assert body["linked_external_ids"] == []
    assert body["missing_external_ids"] == ["legacy-secret-999"]
    assert PlaylistItem.objects.filter(recording=victim_unpublished).count() == 0


@pytest.mark.django_db
def test_import_api_cors_blocks_untrusted_origin_and_allows_extension(client, user_factory):
    user = user_factory(username="cors_tester", trust_level=1)
    _, raw_token = ImportToken.create_token(user, name="CORS Token")

    with override_settings(DEBUG=False, IMPORT_API_ALLOWED_ORIGINS=[], CSRF_TRUSTED_ORIGINS=[]):
        evil_preflight = client.options(
            "/api/v1/import/status/",
            HTTP_ORIGIN="https://evil.example",
        )
        assert evil_preflight.status_code == 204
        assert "Access-Control-Allow-Origin" not in evil_preflight

        evil_get = client.get(
            "/api/v1/import/status/",
            HTTP_ORIGIN="https://evil.example",
            HTTP_AUTHORIZATION=f"Bearer {raw_token}",
        )
        assert evil_get.status_code == 200
        assert "Access-Control-Allow-Origin" not in evil_get

        ext_origin = "chrome-extension://abcdef"
        ext_get = client.get(
            "/api/v1/import/status/",
            HTTP_ORIGIN=ext_origin,
            HTTP_AUTHORIZATION=f"Bearer {raw_token}",
        )
        assert ext_get.status_code == 200
        assert ext_get["Access-Control-Allow-Origin"] == ext_origin


@pytest.mark.django_db
def test_invalid_midi_without_mthd_rejected_in_upload_and_import(
    client,
    user_factory,
    site_config,
    organ_chord_wav,
):
    uploader = user_factory(username="midi_tester", trust_level=1)
    client.force_login(uploader)

    # 1. Direct upload studio api_upload_init rejects non-MThd MIDI
    bad_midi = SimpleUploadedFile(
        "fake.mid",
        b"<html>not a midi file</html>",
        content_type="audio/midi",
    )
    init_resp = client.post(
        "/recordings/api/upload/init/",
        data={
            "title": "Bad MIDI Upload",
            "rights_confirmed": "1",
            "audio_filename": "organ.wav",
            "audio_size_bytes": "8192",
            "_form_token": make_form_timing_token(),
            "altcha": solve_altcha_challenge(),
            "website_url": "",
            "midi_file": bad_midi,
        },
    )
    assert init_resp.status_code == 400
    assert "MThd" in init_resp.json()["error"]

    # 2. Import API api_import_recording_complete rejects non-MThd MIDI and cleans it up
    _, raw_token = ImportToken.create_token(uploader, name="MIDI Import Token")
    wav_bytes = organ_chord_wav.read_bytes()
    bad_midi_bytes = b"NOTM" + b"\x00" * 64

    imp_init = client.post(
        "/api/v1/import/recordings/init/",
        data=json.dumps(
            {
                "external_source_id": "midi-bad-1",
                "title": "Imported Bad MIDI",
                "rights_confirmed": True,
                "audio_filename": "organ.wav",
                "audio_size_bytes": len(wav_bytes),
                "midi_filename": "fake.mid",
                "midi_size_bytes": len(bad_midi_bytes),
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert imp_init.status_code == 201
    imp_data = imp_init.json()

    put_audio = client.put(
        imp_data["audio_upload"]["url"],
        data=wav_bytes,
        content_type="audio/wav",
    )
    assert put_audio.status_code == 200

    put_midi = client.put(
        imp_data["midi_upload"]["url"],
        data=bad_midi_bytes,
        content_type="audio/midi",
    )
    assert put_midi.status_code == 200

    imp_complete = client.post(
        f"/api/v1/import/recordings/{imp_data['recording_id']}/complete/",
        data=json.dumps(
            {
                "audio_object_key": imp_data["audio_upload"]["object_key"],
                "midi_object_key": imp_data["midi_upload"]["object_key"],
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert imp_complete.status_code == 400
    assert "MThd" in imp_complete.json()["error"]
    assert LocalStorage().head(imp_data["midi_upload"]["object_key"]) is None


@pytest.mark.django_db
def test_malformed_uuids_in_post_endpoints_never_500(client, user_factory, site_config):
    user = user_factory(username="uuid_fuzzer", trust_level=1)
    client.force_login(user)

    playlist = Playlist.objects.create(owner=user, title="UUID Test Playlist")
    recital = Recital.objects.create(curator=user, title="UUID Test Recital")
    category = ForumCategory.objects.create(name="General", slug="general-uuid-test")
    topic = ForumTopic.objects.create(category=category, author=user, title="UUID Test Topic")
    sample_set = SampleSet.objects.create(
        name="UUID Test Organ",
        producer="Test Producer",
        created_by=user,
    )

    # 1. playlist_add_item with bad playlist_id and bad recording_id
    r1 = client.post(
        reverse("recordings:playlist_add_item"),
        data={"playlist_id": "not-a-uuid", "recording_id": "also-bad"},
    )
    assert r1.status_code == 302

    r1b = client.post(
        reverse("recordings:playlist_add_item"),
        data={"playlist_id": str(playlist.pk), "recording_id": "not-a-uuid"},
    )
    assert r1b.status_code == 302

    # 2. recital_add_item with bad recording_id
    r2 = client.post(
        reverse("recordings:recital_add_item", kwargs={"pk": recital.pk}),
        data={"recording_id": "not-a-uuid"},
    )
    assert r2.status_code == 302

    # 3. forum post_reply with bad parent_id
    r3 = client.post(
        reverse("forum:post_reply", kwargs={"pk": topic.pk}),
        data={"parent_id": "not-a-uuid", "body_markdown": "Hello world"},
    )
    assert r3.status_code == 302

    # 4. catalog sample_set_edit: regular ROLE_USER gets 403, Sample Producer handles bad delete_photo_id with 302 (no 500)
    r4_denied = client.post(
        reverse("catalog:sample_set_edit", kwargs={"slug": sample_set.slug}),
        data={"delete_photo_id": "not-a-uuid"},
    )
    assert r4_denied.status_code == 403

    producer = user_factory(
        username="uuid_fuzzer_producer",
        role=User.ROLE_SAMPLE_PRODUCER,
        trust_level=1,
    )
    client.force_login(producer)
    # Producer cannot edit another user's SampleSet unless granted maintainer permission
    r4_unowned = client.post(
        reverse("catalog:sample_set_edit", kwargs={"slug": sample_set.slug}),
        data={"delete_photo_id": "not-a-uuid"},
    )
    assert r4_unowned.status_code == 403

    sample_set.maintainers.add(producer)
    r4 = client.post(
        reverse("catalog:sample_set_edit", kwargs={"slug": sample_set.slug}),
        data={"delete_photo_id": "not-a-uuid"},
    )
    assert r4.status_code == 302


# =============================================================================
# 7. Production Safety CLI, seed_demo Guard, and /core/healthz/
# =============================================================================


@pytest.mark.django_db
def test_seed_demo_refuses_non_debug_without_flag():
    with override_settings(DEBUG=False):
        with pytest.raises(CommandError, match="Refusing to run seed_demo"):
            call_command("seed_demo")


@pytest.mark.django_db
def test_check_production_safety_fails_on_dev_defaults_and_passes_on_hardened_settings(
    tmp_path,
    user_factory,
):
    # 1. Default/dev settings + demo user with weak password MUST fail
    user_factory(
        username="admin",
        email="admin@virtual-pipe-organ.local",
        password="admin12345",
        is_staff=True,
        is_superuser=True,
    )
    out_fail = io.StringIO()
    with override_settings(
        DEBUG=True,
        SECRET_KEY="dev-insecure-change-me-in-production",
        ALLOWED_HOSTS=["localhost", "127.0.0.1", "testserver"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            call_command("check_production_safety", "--json", stdout=out_fail)
        assert exc_info.value.code == 1

    fail_report = json.loads(out_fail.getvalue())
    assert fail_report["ok"] is False
    assert fail_report["summary"]["fail"] > 0
    checks_by_id = {c["id"]: c for c in fail_report["checks"]}
    assert checks_by_id["debug_disabled"]["status"] == "FAIL"
    assert checks_by_id["secret_key_strong"]["status"] == "FAIL"
    assert checks_by_id["demo_and_default_accounts"]["status"] == "FAIL"

    # Remove the demo account so DB is clean for the passing check
    User.objects.all().delete()

    # 2. Hardened production settings PASS non-strict check (SQLite is WARN only, 0 FAILs)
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

    out_pass = io.StringIO()
    prod_secret = secrets.token_urlsafe(52)
    prod_altcha = secrets.token_urlsafe(40)
    with override_settings(
        DEBUG=False,
        SECRET_KEY=prod_secret,
        ALTCHA_HMAC_KEY=prod_altcha,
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
    ):
        call_command("check_production_safety", "--json", stdout=out_pass)

    pass_report = json.loads(out_pass.getvalue())
    assert pass_report["ok"] is True
    assert pass_report["summary"]["fail"] == 0
    pass_checks = {c["id"]: c for c in pass_report["checks"]}
    assert pass_checks["database_backend"]["status"] == "WARN"
    assert pass_checks["debug_disabled"]["status"] == "PASS"
    assert pass_checks["secret_key_strong"]["status"] == "PASS"
    assert pass_checks["altcha_hmac_key"]["status"] == "PASS"
    assert pass_checks["hot_storage"]["status"] == "PASS"
    assert pass_checks["cold_archive"]["status"] == "PASS"
    assert pass_checks["db_backup_configured"]["status"] == "PASS"
    assert pass_checks["db_backup_delete_isolation"]["status"] == "PASS"
    assert pass_checks["demo_and_default_accounts"]["status"] == "PASS"


@pytest.mark.django_db
def test_healthz_returns_200_during_maintenance_mode(client, site_config):
    site_config.maintenance_mode = True
    site_config.save(update_fields=["maintenance_mode"])

    # Normal page returns 503 during maintenance mode for guests
    home_resp = client.get("/")
    assert home_resp.status_code == 503

    # /core/healthz/ remains 200 OK during maintenance mode
    health_resp = client.get("/core/healthz/")
    assert health_resp.status_code == 200
    assert b"ok" in health_resp.content.lower()
