"""End-to-end tests for the Contrebombarde Legacy Import API, tokens, priority, and CLI parser."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from urllib.parse import urlparse

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import SampleSet
from apps.core.models import AuditLog
from apps.forum.models import ForumTopic
from apps.importer.models import ImportToken
from apps.media_pipeline.models import MediaAsset, TranscodeJob
from apps.media_pipeline.worker import claim_next_job, run_once
from apps.recordings.models import Playlist, PlaylistItem, Recording
from tools.cb_migrate.cli import _collect_all_uploads
from tools.cb_migrate.parser import ContrebombardeParser

pytestmark = pytest.mark.django_db


def test_import_token_dashboard_lifecycle_and_cors(client, user_factory):
    user = user_factory(username="migrator_claire", trust_level=1)
    client.force_login(user)

    # Dashboard renders cleanly
    dash = client.get(reverse("importer:dashboard"))
    assert dash.status_code == 200

    # Create token via UI -> shown once via session
    create_resp = client.post(
        reverse("importer:token_create"),
        {"name": "Chrome Extension", "ttl_hours": "24"},
    )
    assert create_resp.status_code == 302
    dash_after = client.get(reverse("importer:dashboard"))
    html = dash_after.content.decode("utf-8")
    assert "cbimp_" in html

    token_obj = ImportToken.objects.get(user=user, name="Chrome Extension")
    assert token_obj.is_active

    # CORS preflight works
    opt_resp = client.options("/api/v1/import/status/", HTTP_ORIGIN="chrome-extension://abcdef")
    assert opt_resp.status_code == 204
    assert opt_resp["Access-Control-Allow-Origin"] == "chrome-extension://abcdef"

    # Invalid token rejected
    bad_resp = client.get(
        "/api/v1/import/status/",
        HTTP_AUTHORIZATION="Bearer cbimp_invalid_token_value",
    )
    assert bad_resp.status_code == 401

    # Revoke token via UI -> cannot be used
    token_obj2, raw_token = ImportToken.create_token(user, name="CLI Test", ttl_hours=24)
    ok_resp = client.get("/api/v1/import/status/", HTTP_AUTHORIZATION=f"Bearer {raw_token}")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["ok"] is True

    revoke_resp = client.post(reverse("importer:token_revoke", kwargs={"pk": token_obj2.pk}))
    assert revoke_resp.status_code == 302
    revoked_check = client.get("/api/v1/import/status/", HTTP_AUTHORIZATION=f"Bearer {raw_token}")
    assert revoked_check.status_code == 401


def test_import_profile_and_owned_sample_sets(client, user_factory):
    user = user_factory(username="organist_marc", trust_level=1, bio="Existing bio")
    existing_ss = SampleSet.objects.create(
        name="Caen St. Étienne — Cavaillé-Coll",
        producer="Sonus Paradisi",
        acoustics=SampleSet.Acoustics.WET,
    )
    _, raw_token = ImportToken.create_token(user, name="CLI", ttl_hours=24)

    resp = client.post(
        "/api/v1/import/profile/",
        data=json.dumps(
            {
                "bio": "New legacy bio (should not overwrite)",
                "location": "Lyon, France",
                "vpo_setup": "3-manual MIDI console, Hauptwerk 8",
                "overwrite": False,
                "create_missing_sample_sets": True,
                "owned_sample_sets": [
                    {"name": "Caen St. Étienne — Cavaillé-Coll", "producer": "Sonus Paradisi"},
                    {"name": "Zwolle Schnitger", "producer": "Sonus Paradisi", "acoustics": "wet"},
                ],
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert len(payload["matched"]) == 1
    # Regular ROLE_USER cannot create missing SampleSets via API; unknown sets stay unmatched
    assert payload["created"] == []
    assert payload["unmatched"] == ["Zwolle Schnitger"]
    assert payload["owned_total"] == 1

    user.refresh_from_db()
    assert user.bio == "Existing bio"  # preserved because overwrite=False
    assert user.location == "Lyon, France"
    assert "Hauptwerk 8" in user.vpo_setup
    assert user.owned_sample_sets.filter(pk=existing_ss.pk).exists()
    assert not SampleSet.objects.filter(name="Zwolle Schnitger").exists()
    assert AuditLog.objects.filter(action="importer.profile_migrated", actor=user).exists()

    # A ROLE_SAMPLE_PRODUCER IS permitted to create missing SampleSets during profile import
    producer = user_factory(
        username="producer_marc",
        role=User.ROLE_SAMPLE_PRODUCER,
        trust_level=1,
    )
    _, prod_token = ImportToken.create_token(producer, name="Producer CLI", ttl_hours=24)
    prod_resp = client.post(
        "/api/v1/import/profile/",
        data=json.dumps(
            {
                "create_missing_sample_sets": True,
                "owned_sample_sets": [
                    {"name": "Caen St. Étienne — Cavaillé-Coll", "producer": "Sonus Paradisi"},
                    {"name": "Zwolle Schnitger", "producer": "Sonus Paradisi", "acoustics": "wet"},
                ],
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {prod_token}",
    )
    assert prod_resp.status_code == 200
    prod_payload = prod_resp.json()
    assert prod_payload["ok"] is True
    assert len(prod_payload["matched"]) == 1
    assert len(prod_payload["created"]) == 1
    assert prod_payload["owned_total"] == 2
    assert SampleSet.objects.filter(name="Zwolle Schnitger").exists()


def test_import_recording_e2e_preserves_date_defers_forum_and_deduplicates(
    client, user_factory, organ_chord_wav
):
    user = user_factory(username="organist_bach", trust_level=1)
    _, raw_token = ImportToken.create_token(user, name="Extension", ttl_hours=24)
    wav_bytes = organ_chord_wav.read_bytes()
    midi_bytes = b"MThd\x00\x00\x00\x06\x00\x01\x00\x01\x00\x60MTrk\x00\x00\x00\x04\x00\xff\x2f\x00"

    # 1. Missing rights_confirmed must fail with 400
    bad_init = client.post(
        "/api/v1/import/recordings/init/",
        data=json.dumps(
            {
                "external_source_id": "64698",
                "title": "BWV 565",
                "rights_confirmed": False,
                "audio_filename": "bwv565.wav",
                "audio_size_bytes": len(wav_bytes),
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert bad_init.status_code == 400

    # 2. Valid init with historical date (2019) & deferred forum thread
    historical_iso = "2019-06-15T14:30:00Z"
    init_resp = client.post(
        "/api/v1/import/recordings/init/",
        data=json.dumps(
            {
                "external_source": "contrebombarde_legacy",
                "external_source_id": "64698",
                "title": "Toccata & Fugue in D minor",
                "composer_name": "Johann Sebastian Bach",
                "catalogue_number": "BWV 565",
                "sample_sets": [{"name": "Rotterdam Laurenskerk", "producer": "Sonus Paradisi"}],
                "registration_notes": "Plenum 16' 8' 4' 2' Mixtur",
                "rights_confirmed": True,
                "original_published_at": historical_iso,
                "suppress_auto_forum_topic": True,
                "audio_filename": "bwv565.wav",
                "audio_size_bytes": len(wav_bytes),
                "audio_content_type": "audio/wav",
                "midi_filename": "bwv565.mid",
                "midi_size_bytes": len(midi_bytes),
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert init_resp.status_code == 201
    init_data = init_resp.json()
    assert init_data["already_exists"] is False
    rec_id = init_data["recording_id"]

    # 3. Direct PUT audio & MIDI to LocalStorage signed endpoints
    audio_path = urlparse(init_data["audio_upload"]["url"]).path
    put_audio = client.put(audio_path, data=wav_bytes, content_type="audio/wav")
    assert put_audio.status_code == 200

    midi_path = urlparse(init_data["midi_upload"]["url"]).path
    put_midi = client.put(midi_path, data=midi_bytes, content_type="audio/midi")
    assert put_midi.status_code == 200

    # 4. Complete upload -> queues low-priority TranscodeJob
    comp_resp = client.post(
        f"/api/v1/import/recordings/{rec_id}/complete/",
        data=json.dumps(
            {
                "audio_object_key": init_data["audio_upload"]["object_key"],
                "midi_object_key": init_data["midi_upload"]["object_key"],
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert comp_resp.status_code == 200
    job = TranscodeJob.objects.get(recording_id=rec_id)
    assert job.priority == TranscodeJob.PRIORITY_BULK_IMPORT

    # 5. Process transcode & cold archive
    assert run_once("test-import-worker") is True
    rec = Recording.objects.get(pk=rec_id)
    assert rec.status == Recording.STATUS_PUBLISHED
    # Historical date preserved!
    assert rec.published_at == datetime(2019, 6, 15, 14, 30, 0, tzinfo=dt_timezone.utc)
    # Forum topic was deferred (NOT auto-created)!
    assert not ForumTopic.objects.filter(recording=rec).exists()
    # MIDI + Opus + verified FLAC archive exist
    assert MediaAsset.objects.filter(recording=rec, role=MediaAsset.ROLE_MIDI).exists()
    assert MediaAsset.objects.filter(
        recording=rec, role=MediaAsset.ROLE_ARCHIVE_FLAC, archive_verified=True
    ).exists()

    # 6. Idempotent re-import skips duplicate cleanly
    dup_resp = client.post(
        "/api/v1/import/recordings/init/",
        data=json.dumps(
            {
                "external_source": "contrebombarde_legacy",
                "external_source_id": "64698",
                "title": "Toccata & Fugue in D minor",
                "rights_confirmed": True,
                "audio_filename": "bwv565.wav",
                "audio_size_bytes": len(wav_bytes),
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert dup_resp.status_code == 200
    assert dup_resp.json()["already_exists"] is True
    assert dup_resp.json()["recording_id"] == rec_id

    # 7. Status API lists 64698 in existing_ids
    status_resp = client.get("/api/v1/import/status/", HTTP_AUTHORIZATION=f"Bearer {raw_token}")
    assert "64698" in status_resp.json()["existing_ids"]

    # 8. On-demand "Start Discussion" lazily creates linked ForumTopic + first comment
    client.force_login(user)
    disc_resp = client.post(
        reverse("recordings:start_discussion", kwargs={"pk": rec.pk}),
        {"body_markdown": "Great memories recording this in 2019!"},
    )
    assert disc_resp.status_code == 302
    topic = ForumTopic.objects.get(recording=rec)
    assert topic.posts.filter(body_markdown__icontains="2019").exists()


def test_live_upload_priority_jumps_ahead_of_bulk_import(user_factory):
    user = user_factory(username="prio_tester", trust_level=1)
    earlier = timezone.now() - timedelta(minutes=5)

    bulk_job = TranscodeJob.objects.create(
        job_type=TranscodeJob.JOB_TRANSCODE,
        priority=TranscodeJob.PRIORITY_BULK_IMPORT,
        run_after=earlier,
    )
    live_job = TranscodeJob.objects.create(
        job_type=TranscodeJob.JOB_TRANSCODE,
        priority=TranscodeJob.PRIORITY_NORMAL,
        run_after=timezone.now(),
    )

    claimed = claim_next_job("prio-worker")
    assert claimed is not None
    assert claimed.id == live_job.id
    assert claimed.id != bulk_job.id


def test_cli_parser_against_legacy_html_fixtures():
    fixtures_dir = Path("tools/cb_migrate/fixtures")
    base_url = "https://www.contrebombarde.com"

    profile_html = (fixtures_dir / "sample_profile.html").read_text(encoding="utf-8")
    uploads_html = (fixtures_dir / "sample_uploads.html").read_text(encoding="utf-8")
    rec_html = (fixtures_dir / "sample_recording.html").read_text(encoding="utf-8")

    parser = ContrebombardeParser()
    auth = parser.parse_logged_in_user(profile_html, base_url)
    assert auth["logged_in"] is True
    assert auth["username"]

    prof = parser.parse_profile_and_sample_sets(profile_html, base_url)
    assert len(prof["owned_sample_sets"]) >= 2
    assert prof["vpo_setup"]

    uploads = parser.parse_uploads_list(uploads_html, base_url)
    assert any(item["external_source_id"] == "64698" for item in uploads["items"])

    detail = parser.parse_recording_detail(rec_html, base_url, "64698")
    assert detail["external_source_id"] == "64698"
    assert detail["title"]
    assert detail["audio_url"]
    assert detail["midi_url"]
    assert detail["original_published_at"] is not None


def test_cli_parser_against_real_contrebombarde_65212():
    fixtures_dir = Path("tools/cb_migrate/fixtures")
    base_url = "https://www.contrebombarde.com"
    html = (fixtures_dir / "real_music_65212.html").read_text(encoding="utf-8")

    parser = ContrebombardeParser()

    # 1. Logged-in user detection (var logged_user_id + #my_acc_but + /auth/logout)
    auth = parser.parse_logged_in_user(html, base_url)
    assert auth["logged_in"] is True
    assert auth["user_id"] == "5714"
    assert auth["profile_url"] == "https://www.contrebombarde.com/concerthall/user/5714"
    assert auth["feed_url"] == "https://www.contrebombarde.com/concerthall/feed/search/user/5714"
    assert auth["username"] is None

    # 2. Recording detail extraction (strictly scoped to div.side_containers.details)
    detail = parser.parse_recording_detail(html, base_url, "65212")
    assert detail["external_source_id"] == "65212"
    assert detail["title"] == "Fantasy on Old Christmas Carols"
    assert detail["uploader_user_id"] == "5480"
    assert detail["uploader_username"] == "WAF80"
    assert detail["uploader_profile_url"] == "https://www.contrebombarde.com/concerthall/user/5480"
    assert detail["original_published_at"] == "2026-12-20T00:00:00Z"
    assert detail["composer_name"] == "Blair, Hugh"
    assert detail["sample_sets"] == [
        {
            "name": "Eule organ Mercator-Hall Duisburg",
            "producer": "Pipeloops",
            "official_url": "https://www.contrebombarde.com/concerthall/organs/view_organ/525",
        }
    ]
    assert detail["vpo_software_name"] == "Hauptwerk"
    assert detail["vpo_software_version"] == "VIII"
    assert detail["period_genre_name"] == "Romantic"
    assert detail["description"] == (
        'This lovely fantasy on old christmas carols is a very effective and well-made '
        'example of Victorian christmas music. It uses the carols "God rest ye merry, '
        'gentlemen", "Good King Wenceslas", and "A Virgin unspotted."\n\n'
        "It fits the beautiful Eule of Duisburg very well, as it is build with a british "
        "townhall organ in mind."
    )
    assert detail["is_live_performance"] is True
    assert detail["acoustics"] == ""
    assert (
        detail["audio_url"]
        == "https://www.contrebombarde.com/concerthall/uploads/65212/65212.mp3"
    )
    assert detail["audio_filename"] == "65212.mp3"
    assert (
        detail["cover_url"]
        == "https://www.contrebombarde.com/concerthall/uploads_images/sample_sets/525/225def7470769537be364d.JPG"
    )

    # 3. Auto-detecting external_source_id from var fk_music_id / #music_path
    auto_detail = parser.parse_recording_detail(html, base_url)
    assert auto_detail["external_source_id"] == "65212"

    # 4. Edge-case checks for software splitting, MIDI/Sequenced, Surround, and MM/DD/YY dates
    assert parser.normalize_legacy_date("(12/20/26)") == "2026-12-20T00:00:00Z"
    assert parser.normalize_legacy_date("01/05/09") == "2009-01-05T00:00:00Z"

    variant_html = (
        html.replace("Hauptwerk VIII", "GrandOrgue 3.14")
        .replace("<td>Live</td>", "<td>MIDI</td>")
        .replace("<td>Stereo</td>", "<td>Surround (4-channel)</td>")
    )
    variant = parser.parse_recording_detail(variant_html, base_url, "65212")
    assert variant["vpo_software_name"] == "GrandOrgue"
    assert variant["vpo_software_version"] == "3.14"
    assert variant["is_live_performance"] is False
    assert variant["acoustics"] == "surround"

    sweelinq_html = html.replace("Hauptwerk VIII", "Sweelinq").replace(
        "<td>Live</td>", "<td>Sequenced</td>"
    )
    sweelinq = parser.parse_recording_detail(sweelinq_html, base_url, "65212")
    assert sweelinq["vpo_software_name"] == "Sweelinq"
    assert sweelinq["vpo_software_version"] == ""
    assert sweelinq["is_live_performance"] is False

    # 5. zAudio JS fallback & og:title / og:image fallbacks when DOM elements are absent
    minimal_html = """
    <html>
      <head>
        <meta property="og:title" content="Concert Hall Piece: Fantasy on Old Christmas Carols">
        <meta property="og:image" content="https://www.contrebombarde.com/concerthall/uploads_images/sample_sets/525/225def7470769537be364d_thumb.JPG">
      </head>
      <body>
        <script>var logged_user_id = 5714; var fk_music_id = 65212; var fk_user_id = 5480;</script>
        <script>
          new zAudio({divId:'player'}, [{url: "https://www.contrebombarde.com/concerthall/uploads/65212/65212.mp3"}]);
        </script>
      </body>
    </html>
    """
    min_auth = parser.parse_logged_in_user(minimal_html, base_url)
    assert min_auth["logged_in"] is True
    assert min_auth["user_id"] == "5714"
    assert min_auth["profile_url"] == "https://www.contrebombarde.com/concerthall/user/5714"
    assert min_auth["feed_url"] == "https://www.contrebombarde.com/concerthall/feed/search/user/5714"

    min_detail = parser.parse_recording_detail(minimal_html, base_url)
    assert min_detail["external_source_id"] == "65212"
    assert min_detail["title"] == "Fantasy on Old Christmas Carols"
    assert min_detail["uploader_user_id"] == "5480"
    assert (
        min_detail["audio_url"]
        == "https://www.contrebombarde.com/concerthall/uploads/65212/65212.mp3"
    )
    assert min_detail["audio_filename"] == "65212.mp3"
    assert (
        min_detail["cover_url"]
        == "https://www.contrebombarde.com/concerthall/uploads_images/sample_sets/525/225def7470769537be364d_thumb.JPG"
    )


def test_cli_parser_against_real_contrebombarde_user_5480_fixtures():
    fixtures_dir = Path("tools/cb_migrate/fixtures")
    base_url = "https://www.contrebombarde.com"
    parser = ContrebombardeParser()

    # 1. Real Profile (real_profile_5480.html)
    profile_html = (fixtures_dir / "real_profile_5480.html").read_text(encoding="utf-8")
    auth = parser.parse_logged_in_user(profile_html, base_url)
    assert auth["logged_in"] is True
    assert auth["user_id"] == "5714"
    assert auth["profile_url"] == "https://www.contrebombarde.com/concerthall/user/5714"

    prof = parser.parse_profile_and_sample_sets(profile_html, base_url)
    assert prof["profile_username"] == "WAF80"
    assert prof["profile_user_id"] == "5480"
    assert prof["bio"] == "Hi, I am a mathematician and an enthusiastic organist since I was 14."
    assert prof["vpo_setup"] == (
        "Operating system: Windows 8\n"
        "System: PC\n"
        "RAM: 64 GB\n"
        "Software(s): Hauptwerk VI"
    )
    assert "Silbermann" not in prof["vpo_setup"]
    assert "Esztergom" not in prof["vpo_setup"]
    assert prof["uploads_url"] == "https://www.contrebombarde.com/concerthall/user/5480/uploads"
    assert (
        prof["playlists_url"]
        == "https://www.contrebombarde.com/concerthall/user/5480/playlists"
    )
    assert (
        prof["avatar_url"]
        == "https://www.contrebombarde.com/concerthall/uploads_images/thumbnails/user/5480/f30789c15d.jpg"
    )

    sample_sets = prof["owned_sample_sets"]
    assert len(sample_sets) == 39
    for ss in sample_sets:
        assert ss["name"] == ss["name"].strip()
        assert ss["name"]
        assert ss["producer"] == ""
        assert ss["official_url"].startswith(
            "https://www.contrebombarde.com/concerthall/organs/view_organ/"
        )
    assert sample_sets[0] == {
        "name": "1732 Andreas Silbermann, Ebersmünster, France",
        "producer": "",
        "official_url": "https://www.contrebombarde.com/concerthall/organs/view_organ/91",
    }
    assert sample_sets[-1] == {
        "name": "Weinheim",
        "producer": "",
        "official_url": "https://www.contrebombarde.com/concerthall/organs/view_organ/182",
    }
    ss_names = {ss["name"] for ss in sample_sets}
    assert "Esztergom" in ss_names
    assert "Urakami Pipe Organ Samples" in ss_names
    assert "Furtwängler & Hammer Imperial Cathedral Königslutter" in ss_names
    assert "Święta Lipka" in ss_names

    # 2. Real Uploads listing with "View All" link (real_uploads_5480.html)
    uploads_html = (fixtures_dir / "real_uploads_5480.html").read_text(encoding="utf-8")
    uploads = parser.parse_uploads_list(uploads_html, base_url)
    assert (
        uploads["view_all_url"]
        == "https://www.contrebombarde.com/concerthall/user/5480/uploads/view_all"
    )
    assert uploads["next_page_url"] is None
    assert uploads["items"] == [
        {
            "external_source_id": "65212",
            "title": "Fantasy on Old Christmas Carols",
            "url": "https://www.contrebombarde.com/concerthall/music/65212",
            "composer_name": "Blair, Hugh",
            "organ_name": "Eule organ Mercator-Hall Duisburg",
            "organ_url": "https://www.contrebombarde.com/concerthall/organs/view_organ/525",
            "period_genre_name": "Romantic",
            "date_text": "12/20/26",
            "original_published_at": "2026-12-20T00:00:00Z",
        },
        {
            "external_source_id": "65204",
            "title": "Vom Himmel hoch, da komm ich, op 65.10",
            "url": "https://www.contrebombarde.com/concerthall/music/65204",
            "composer_name": "Karg-Elert, Sigfrid",
            "organ_name": "Lutherkirche Bad Harzburg, Sauer/Scheffler",
            "organ_url": "",
            "period_genre_name": "Romantic",
            "date_text": "12/19/26",
            "original_published_at": "2026-12-19T00:00:00Z",
        },
    ]

    # 3. Real Uploads "View All" page (real_uploads_all_5480.html)
    uploads_all_html = (fixtures_dir / "real_uploads_all_5480.html").read_text(encoding="utf-8")
    uploads_all = parser.parse_uploads_list(uploads_all_html, base_url)
    assert uploads_all["view_all_url"] is None
    assert uploads_all["next_page_url"] is None
    assert [it["external_source_id"] for it in uploads_all["items"]] == [
        "65212",
        "65204",
        "65096",
        "64490",
        "49534",
    ]
    assert uploads_all["items"][3] == {
        "external_source_id": "64490",
        "title": "6 Studien für den Pedalflügel, op 65.2 - Mit innigem Ausdruck",
        "url": "https://www.contrebombarde.com/concerthall/music/64490",
        "composer_name": "Schumann, Robert",
        "organ_name": "Schwerin, Dom, Ladegast Organ",
        "organ_url": "",
        "period_genre_name": "Romantic",
        "date_text": "07/10/26",
        "original_published_at": "2026-07-10T00:00:00Z",
    }
    assert uploads_all["items"][4] == {
        "external_source_id": "49534",
        "title": "Premier dimanche de l'Avent (The First Sunday of Advent)",
        "url": "https://www.contrebombarde.com/concerthall/music/49534",
        "composer_name": "Chauvet, Charles-Alexis",
        "organ_name": "St. Omer, Cavaillé-Coll 1855",
        "organ_url": "https://www.contrebombarde.com/concerthall/organs/view_organ/171",
        "period_genre_name": "Romantic",
        "date_text": "11/28/21",
        "original_published_at": "2021-11-28T00:00:00Z",
    }

    # Verify _collect_all_uploads follows view_all_url in 1 hop
    class _StubLegacy:
        def __init__(self) -> None:
            self.fetched: list[str] = []

        def fetch_html(self, url: str) -> tuple[str, str]:
            self.fetched.append(url)
            if url.endswith("/view_all"):
                return uploads_all_html, url
            return uploads_html, url

    stub_legacy = _StubLegacy()
    collected = _collect_all_uploads(
        stub_legacy,  # type: ignore[arg-type]
        "https://www.contrebombarde.com/concerthall/user/5480/uploads",
    )
    assert stub_legacy.fetched == [
        "https://www.contrebombarde.com/concerthall/user/5480/uploads",
        "https://www.contrebombarde.com/concerthall/user/5480/uploads/view_all",
    ]
    assert [it["external_source_id"] for it in collected] == [
        "65212",
        "65204",
        "65096",
        "64490",
        "49534",
    ]

    # 4. Real Playlists listing (real_playlists_5480.html)
    playlists_html = (fixtures_dir / "real_playlists_5480.html").read_text(encoding="utf-8")
    pl_list = parser.parse_playlists_list(playlists_html, base_url)
    assert pl_list["playlists"] == [
        {
            "external_source_id": "2244",
            "title": "Chauvet - 9 Offertoires pour l'Advent et le temps de Noel",
            "url": "https://www.contrebombarde.com/concerthall/playlist/listen/2244",
            "piece_count": 9,
        },
        {
            "external_source_id": "2198",
            "title": "Nivers - Hymns",
            "url": "https://www.contrebombarde.com/concerthall/playlist/listen/2198",
            "piece_count": 13,
        },
        {
            "external_source_id": "2196",
            "title": "Clérambault Première Suite d'orgue",
            "url": "https://www.contrebombarde.com/concerthall/playlist/listen/2196",
            "piece_count": 7,
        },
        {
            "external_source_id": "2172",
            "title": "Boyvin 1. Livre d'Orgue - Suite du premier ton",
            "url": "https://www.contrebombarde.com/concerthall/playlist/listen/2172",
            "piece_count": 3,
        },
        {
            "external_source_id": "2170",
            "title": "Pierre Du Mage - Suite",
            "url": "https://www.contrebombarde.com/concerthall/playlist/listen/2170",
            "piece_count": 8,
        },
        {
            "external_source_id": "2119",
            "title": "Louis Lefebure-Wely: Meditationas Religiosas",
            "url": "https://www.contrebombarde.com/concerthall/playlist/listen/2119",
            "piece_count": 9,
        },
        {
            "external_source_id": "2114",
            "title": "Clerambault, Deuxième Suite",
            "url": "https://www.contrebombarde.com/concerthall/playlist/listen/2114",
            "piece_count": 7,
        },
    ]

    # 5. Real Playlist detail (real_playlist_2244.html)
    pl_detail_html = (fixtures_dir / "real_playlist_2244.html").read_text(encoding="utf-8")
    pl_detail = parser.parse_playlist_detail(pl_detail_html, base_url)
    assert pl_detail["external_source_id"] == "2244"
    assert pl_detail["title"] == "Chauvet - 9 Offertoires pour l'Advent et le temps de Noel"
    tracks = pl_detail["tracks"]
    assert len(tracks) == 9
    assert [t["external_source_id"] for t in tracks] == [
        "49534",
        "49696",
        "49872",
        "50224",
        "50302",
        "50220",
        "50241",
        "50260",
        "50303",
    ]
    assert tracks[0] == {
        "external_source_id": "49534",
        "title": "Premier dimanche de l'Avent (The First Sunday of Advent)",
        "artist": "WAF80",
        "audio_url": "https://www.contrebombarde.com/concerthall/uploads/49534/49534.mp3",
        "page_url": "https://www.contrebombarde.com/concerthall/music/49534",
    }
    assert tracks[-1] == {
        "external_source_id": "50303",
        "title": "Offertoire pour l'Epiphanie",
        "artist": "WAF80",
        "audio_url": "https://www.contrebombarde.com/concerthall/uploads/50303/50303.mp3",
        "page_url": "https://www.contrebombarde.com/concerthall/music/50303",
    }
    assert all(t["artist"] == "WAF80" for t in tracks)

    # 6. CometChat audio safety in parse_recording_detail
    cometchat_html = """
    <html>
      <body>
        <div class="section_title"><h1>Test Piece</h1></div>
        <audio id="messageBeep" style="display:none;">
          <source src="/concerthall/cometchat/sounds/beep.mp3" type="audio/mpeg">
        </audio>
        <script>
          var fk_music_id = 65212;
          new zAudio({divId:'player'}, [{url: "https://www.contrebombarde.com/concerthall/uploads/65212/65212.mp3"}]);
        </script>
      </body>
    </html>
    """
    rec_safe = parser.parse_recording_detail(cometchat_html, base_url)
    assert (
        rec_safe["audio_url"]
        == "https://www.contrebombarde.com/concerthall/uploads/65212/65212.mp3"
    )
    assert rec_safe["audio_filename"] == "65212.mp3"

    cometchat_only_html = """
    <html>
      <body>
        <div class="section_title"><h1>Beep Only</h1></div>
        <audio id="messageBeep" src="/concerthall/cometchat/sounds/beep.mp3"></audio>
      </body>
    </html>
    """
    rec_none = parser.parse_recording_detail(cometchat_only_html, base_url, "99999")
    assert rec_none["audio_url"] is None
    assert rec_none["audio_filename"] is None


def test_cli_parse_local_subcommand_new_flags(capsys):
    from tools.cb_migrate.cli import main as cli_main

    rc = cli_main(
        [
            "parse-local",
            "--profile",
            "tools/cb_migrate/fixtures/real_profile_5480.html",
            "--uploads",
            "tools/cb_migrate/fixtures/real_uploads_5480.html",
            "--playlists",
            "tools/cb_migrate/fixtures/real_playlists_5480.html",
            "--playlist-detail",
            "tools/cb_migrate/fixtures/real_playlist_2244.html",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["profile"]["profile_username"] == "WAF80"
    assert len(payload["profile"]["owned_sample_sets"]) == 39
    assert (
        payload["uploads"]["view_all_url"]
        == "https://www.contrebombarde.com/concerthall/user/5480/uploads/view_all"
    )
    assert len(payload["playlists"]["playlists"]) == 7
    assert payload["playlist_detail"]["external_source_id"] == "2244"
    assert len(payload["playlist_detail"]["tracks"]) == 9


def test_import_playlist_api_e2e_and_idempotency(client, user_factory):
    user = user_factory(username="waf80_migrator", trust_level=1)
    _, raw_token = ImportToken.create_token(user, name="Playlist CLI", ttl_hours=24)

    # Create 3 already-imported recordings for this user
    r1 = Recording.objects.create(
        uploader=user,
        title="Premier dimanche de l'Avent",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
        external_source="contrebombarde_legacy",
        external_source_id="49534",
    )
    r2 = Recording.objects.create(
        uploader=user,
        title="Deuxième dimanche de l'Avent",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
        external_source="contrebombarde_legacy",
        external_source_id="49696",
    )
    r3 = Recording.objects.create(
        uploader=user,
        title="Troisième dimanche de l'Avent",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
        external_source="contrebombarde_legacy",
        external_source_id="49872",
    )

    # 1. Create playlist with 3 existing + 1 missing external ID in specific order
    resp = client.post(
        "/api/v1/import/playlists/",
        data=json.dumps(
            {
                "external_source": "contrebombarde_legacy",
                "external_source_id": "2244",
                "title": "Chauvet - 9 Offertoires pour l'Advent et le temps de Noel",
                "is_public": True,
                "recording_external_ids": ["49872", "49534", "50224", "49696"],
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["ok"] is True
    assert data["created"] is True
    assert data["title"] == "Chauvet - 9 Offertoires pour l'Advent et le temps de Noel"
    assert data["linked_external_ids"] == ["49872", "49534", "49696"]
    assert data["missing_external_ids"] == ["50224"]

    playlist = Playlist.objects.get(pk=data["playlist_id"], owner=user)
    ordered_recs = list(
        PlaylistItem.objects.filter(playlist=playlist)
        .order_by("position")
        .values_list("recording_id", "position")
    )
    assert ordered_recs == [(r3.id, 1), (r1.id, 2), (r2.id, 3)]
    assert AuditLog.objects.filter(action="importer.playlist_migrated", actor=user).exists()

    # 2. Import the missing track, then re-import the same playlist -> idempotent update (200)
    r4 = Recording.objects.create(
        uploader=user,
        title="Quatrième dimanche de l'Avent",
        status=Recording.STATUS_PUBLISHED,
        published_at=timezone.now(),
        external_source="contrebombarde_legacy",
        external_source_id="50224",
    )
    resp2 = client.post(
        "/api/v1/import/playlists/",
        data=json.dumps(
            {
                "external_source": "contrebombarde_legacy",
                "external_source_id": "2244",
                "title": "Chauvet - 9 Offertoires (Updated)",
                "is_public": True,
                "recording_external_ids": ["49534", "49696", "49872", "50224"],
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_token}",
    )
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["ok"] is True
    assert data2["created"] is False
    assert data2["playlist_id"] == data["playlist_id"]
    assert data2["linked_external_ids"] == ["49534", "49696", "49872", "50224"]
    assert data2["missing_external_ids"] == []
    assert Playlist.objects.filter(owner=user, external_source_id="2244").count() == 1

    playlist.refresh_from_db()
    assert playlist.title == "Chauvet - 9 Offertoires (Updated)"
    ordered_recs2 = list(
        PlaylistItem.objects.filter(playlist=playlist)
        .order_by("position")
        .values_list("recording_id", "position")
    )
    assert ordered_recs2 == [(r1.id, 1), (r2.id, 2), (r3.id, 3), (r4.id, 4)]
