"""End-to-end integration tests for the direct-to-storage media pipeline and worker."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from apps.core.models import ModerationItem
from apps.forum.models import ForumTopic
from apps.media_pipeline import worker
from apps.media_pipeline.ffmpeg_processor import sha256_file
from apps.media_pipeline.models import MediaAsset, TranscodeJob
from apps.media_pipeline.storage import LocalColdArchive, LocalStorage
from apps.recordings.models import Recording
from tests.conftest import make_form_timing_token, solve_altcha_challenge


def _do_upload_flow(client, wav_path: Path, title: str, allow_download: bool = True) -> dict:
    """Run the 3-step upload API (init -> PUT to signed LocalStorage URL -> complete)."""
    wav_bytes = wav_path.read_bytes()
    init_resp = client.post(
        "/recordings/api/upload/init/",
        data={
            "title": title,
            "composer_freetext": "Johann Sebastian Bach",
            "catalogue_number": "BWV 565",
            "acoustics": Recording.ACOUSTICS_WET,
            "allow_download": "1" if allow_download else "0",
            "rights_confirmed": "1",
            "audio_filename": wav_path.name,
            "audio_size_bytes": str(len(wav_bytes)),
            "audio_content_type": "audio/wav",
            "_form_token": make_form_timing_token(),
            "altcha": solve_altcha_challenge(),
            "website_url": "",
        },
    )
    assert init_resp.status_code == 201, f"init failed: {init_resp.status_code} {init_resp.content}"
    init_data = init_resp.json()
    assert init_data["ok"] is True

    upload_target = init_data["upload_target"]
    assert upload_target["method"] == "PUT"
    assert upload_target["url"].startswith("/media-pipeline/local-upload/")

    put_resp = client.put(
        upload_target["url"],
        data=wav_bytes,
        content_type="audio/wav",
    )
    assert put_resp.status_code == 200, f"PUT failed: {put_resp.status_code} {put_resp.content}"
    put_data = put_resp.json()
    assert put_data["ok"] is True
    assert put_data["size_bytes"] == len(wav_bytes)

    complete_resp = client.post(
        init_data["complete_url"],
        data=json.dumps(
            {
                "object_key": upload_target["object_key"],
                "original_filename": wav_path.name,
                "mime_type": "audio/wav",
            }
        ),
        content_type="application/json",
    )
    assert (
        complete_resp.status_code == 200
    ), f"complete failed: {complete_resp.status_code} {complete_resp.content}"
    complete_data = complete_resp.json()
    assert complete_data["ok"] is True
    assert complete_data["status"] == Recording.STATUS_PROCESSING
    return {
        "recording_id": init_data["recording_id"],
        "raw_object_key": upload_target["object_key"],
        "job_id": complete_data["job_id"],
        "job_status_url": complete_data["job_status_url"],
    }


@pytest.mark.django_db
def test_full_upload_transcode_stream_and_cold_archive_e2e(
    client,
    user_factory,
    site_config,
    organ_chord_wav,
    isolated_storage_settings,
):
    """Verify init -> PUT -> complete -> worker -> hot Opus/AAC + 206 Range + download gate + cold FLAC + raw cleanup + forum topic."""
    uploader = user_factory(username="bach_player", trust_level=1)
    listener = user_factory(username="concert_guest", trust_level=1)
    client.force_login(uploader)

    upload_info = _do_upload_flow(
        client,
        organ_chord_wav,
        title="Prelude in C Major (Organ Chord Test)",
        allow_download=False,
    )
    rec_id = upload_info["recording_id"]
    raw_key = upload_info["raw_object_key"]

    hot_storage = LocalStorage()
    cold_archive = LocalColdArchive()

    # Raw upload exists on hot storage before worker executes
    assert hot_storage.resolve_path(raw_key).is_file()

    # Execute queued transcode_and_archive job
    did_work = worker.run_once(worker_id="pytest-worker-1")
    assert did_work is True

    recording = Recording.objects.get(pk=rec_id)
    job = TranscodeJob.objects.get(pk=upload_info["job_id"])
    assert job.status == TranscodeJob.STATUS_COMPLETED
    assert recording.status == Recording.STATUS_PUBLISHED
    assert recording.published_at is not None

    # 1. Verify Opus .webm and AAC .m4a derivatives exist in Hot Storage
    opus_asset = MediaAsset.objects.get(
        recording=recording, role=MediaAsset.ROLE_STREAM_OPUS, deleted_at__isnull=True
    )
    aac_asset = MediaAsset.objects.get(
        recording=recording, role=MediaAsset.ROLE_STREAM_AAC, deleted_at__isnull=True
    )
    opus_path = hot_storage.resolve_path(opus_asset.object_key)
    aac_path = hot_storage.resolve_path(aac_asset.object_key)
    assert opus_path.suffix == ".webm" and opus_path.is_file() and opus_path.stat().st_size > 0
    assert aac_path.suffix == ".m4a" and aac_path.is_file() and aac_path.stat().st_size > 0
    assert opus_path.is_relative_to(isolated_storage_settings["local_media"])
    assert aac_path.is_relative_to(isolated_storage_settings["local_media"])

    # 2. Verify HTTP Range 206 Partial Content streaming & download toggle (403 for non-owner)
    client.force_login(listener)
    stream_url = f"/media-pipeline/stream/{opus_asset.object_key}"
    range_resp = client.get(stream_url, HTTP_RANGE="bytes=0-1023")
    assert range_resp.status_code == 206
    assert range_resp["Accept-Ranges"] == "bytes"
    assert range_resp["Content-Range"].startswith("bytes 0-1023/")
    chunk = b"".join(range_resp.streaming_content)
    assert len(chunk) == 1024

    # allow_download=False blocks ?download=... with 403 for non-owner listener & guest
    blocked_dl = client.get(f"{stream_url}?download=prelude.webm")
    assert blocked_dl.status_code == 403
    client.logout()
    blocked_guest_dl = client.get(f"{stream_url}?download=prelude.webm")
    assert blocked_guest_dl.status_code == 403

    # Flipping allow_download=True enables attachment download with server-derived RFC 5987 filename
    recording.allow_download = True
    recording.save(update_fields=["allow_download"])
    allowed_dl = client.get(f"{stream_url}?download=prelude.webm")
    assert allowed_dl.status_code == 200
    expected_name = "prelude-in-c-major-organ-chord-test.webm"
    assert (
        f'attachment; filename="{expected_name}"; filename*=UTF-8\'\'{expected_name}'
        == allowed_dl["Content-Disposition"]
    )

    # Untrusted ?download=evil.exe must NOT reflect evil.exe
    spoof_dl = client.get(f"{stream_url}?download=evil.exe")
    assert spoof_dl.status_code == 200
    assert "evil.exe" not in spoof_dl["Content-Disposition"]
    assert f'filename="{expected_name}"' in spoof_dl["Content-Disposition"]

    # 3. Verify lossless .flac archive exists in LOCAL_COLD_ARCHIVE_ROOT, archive_verified=True, SHA-256 matches, AND raw .wav deleted from Hot Storage
    flac_asset = MediaAsset.objects.get(
        recording=recording, role=MediaAsset.ROLE_ARCHIVE_FLAC, deleted_at__isnull=True
    )
    assert flac_asset.storage_tier == MediaAsset.TIER_COLD
    assert flac_asset.archive_verified is True
    flac_path = cold_archive.resolve_path(flac_asset.object_key)
    assert flac_path.suffix == ".flac" and flac_path.is_file()
    assert flac_path.is_relative_to(isolated_storage_settings["cold_archive"])
    assert sha256_file(flac_path) == flac_asset.sha256

    raw_asset = MediaAsset.objects.get(recording=recording, role=MediaAsset.ROLE_RAW)
    assert raw_asset.deleted_at is not None
    assert not hot_storage.resolve_path(raw_key).exists()

    # 4. Verify audio metadata & auto-created linked ForumTopic
    assert recording.duration_sec >= 3
    assert recording.integrated_lufs is not None
    assert isinstance(recording.waveform_peaks, list) and len(recording.waveform_peaks) > 0
    assert any(p > 0 for p in recording.waveform_peaks)

    topic = ForumTopic.objects.filter(recording=recording).first()
    assert topic is not None
    assert topic.posts.count() >= 1

    # Verify job_status endpoint reports archive_verified=True
    status_resp = client.get(upload_info["job_status_url"])
    assert status_resp.status_code == 200
    status_json = status_resp.json()
    assert status_json["recording_status"] == Recording.STATUS_PUBLISHED
    assert status_json["archive_verified"] is True


@pytest.mark.django_db
def test_cold_archive_failure_preserves_raw_wav_and_queues_retry(
    client,
    user_factory,
    site_config,
    organ_chord_wav,
):
    """When ColdArchiveBackend.put_and_verify fails, raw .wav MUST NOT be deleted and archive_retry is queued."""
    uploader = user_factory(username="safe_archivist", trust_level=1)
    client.force_login(uploader)

    upload_info = _do_upload_flow(
        client,
        organ_chord_wav,
        title="Fugue Under Cold Archive Outage",
        allow_download=True,
    )
    rec_id = upload_info["recording_id"]
    raw_key = upload_info["raw_object_key"]

    with patch.object(
        LocalColdArchive,
        "put_and_verify",
        return_value=(False, "SFTP unreachable"),
    ) as mock_put:
        did_work = worker.run_once(worker_id="pytest-worker-fail-cold")
        assert did_work is True
        mock_put.assert_called_once()

    recording = Recording.objects.get(pk=rec_id)
    hot_storage = LocalStorage()

    # Hot stream derivatives still succeed and recording publishes
    assert recording.status == Recording.STATUS_PUBLISHED
    assert MediaAsset.objects.filter(
        recording=recording, role=MediaAsset.ROLE_STREAM_OPUS, deleted_at__isnull=True
    ).exists()

    # Safety invariant: raw .wav MUST still exist in Hot Storage and remain active in DB
    raw_asset = MediaAsset.objects.get(recording=recording, role=MediaAsset.ROLE_RAW)
    assert raw_asset.deleted_at is None
    assert hot_storage.resolve_path(raw_key).is_file()

    # No verified cold archive asset was created
    assert not MediaAsset.objects.filter(
        recording=recording, role=MediaAsset.ROLE_ARCHIVE_FLAC, archive_verified=True
    ).exists()

    # An archive_retry TranscodeJob was queued
    retry_job = TranscodeJob.objects.filter(
        recording=recording,
        job_type=TranscodeJob.JOB_ARCHIVE_RETRY,
        status=TranscodeJob.STATUS_QUEUED,
    ).first()
    assert retry_job is not None
    assert "SFTP unreachable" in str(retry_job.payload.get("last_error", ""))


@pytest.mark.django_db
def test_audio_spam_silent_wav_rejected_and_flagged(
    client,
    user_factory,
    site_config,
    silent_wav,
):
    """Uploading a 4-second pure-silence WAV is rejected as audio spam with a ModerationItem."""
    uploader = user_factory(username="silent_spammer", trust_level=1)
    client.force_login(uploader)

    upload_info = _do_upload_flow(
        client,
        silent_wav,
        title="Totally Silent Spam Track",
        allow_download=True,
    )
    rec_id = upload_info["recording_id"]

    did_work = worker.run_once(worker_id="pytest-worker-spam")
    assert did_work is True

    recording = Recording.objects.get(pk=rec_id)
    job = TranscodeJob.objects.get(pk=upload_info["job_id"])

    assert recording.status == Recording.STATUS_FAILED
    assert job.status == TranscodeJob.STATUS_FAILED
    assert "silent" in job.error_log.lower()

    mod_item = ModerationItem.objects.filter(
        reason=ModerationItem.Reason.AUDIO_SPAM,
        target_type=ModerationItem.TargetType.RECORDING,
        target_id=str(recording.pk),
    ).first()
    assert mod_item is not None
    assert "silent" in mod_item.details.lower()

    # No streaming derivatives should be published for rejected spam audio
    assert not MediaAsset.objects.filter(
        recording=recording, role=MediaAsset.ROLE_STREAM_OPUS
    ).exists()
