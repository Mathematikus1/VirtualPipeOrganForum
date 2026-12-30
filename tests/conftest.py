"""Shared pytest fixtures and audio/anti-spam synthesis helpers for Virtual Pipe Organ tests."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import subprocess
import time
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.core.signing import TimestampSigner

from apps.core.antispam import FORM_TIMING_SALT, create_altcha_challenge
from apps.core.models import SiteConfig

User = get_user_model()


@pytest.fixture(autouse=True)
def isolated_storage_settings(settings, tmp_path):
    """Isolate all hot storage, cold archive, transcode tmp, and uploaded media per test."""
    local_media = tmp_path / "hot_media"
    cold_archive = tmp_path / "cold_archive"
    transcode_tmp = tmp_path / "tmp_transcode"
    media_root = tmp_path / "uploads_small"

    for d in (local_media, cold_archive, transcode_tmp, media_root):
        d.mkdir(parents=True, exist_ok=True)

    settings.STORAGE_BACKEND = "local"
    settings.COLD_ARCHIVE_BACKEND = "local"
    settings.LOCAL_MEDIA_ROOT = local_media
    settings.LOCAL_COLD_ARCHIVE_ROOT = cold_archive
    settings.TRANSCODE_TMP_DIR = transcode_tmp
    settings.MEDIA_ROOT = media_root
    settings.STORAGES = {
        **settings.STORAGES,
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": str(media_root)},
        },
    }
    settings.ALTCHA_MAX_NUMBER = 2000
    settings.CAPTCHA_BACKEND = "altcha"

    return {
        "local_media": local_media,
        "cold_archive": cold_archive,
        "transcode_tmp": transcode_tmp,
        "media_root": media_root,
    }


def make_form_timing_token(age_seconds: float = 10.0) -> str:
    """Create a valid signed form timing token aged by ``age_seconds``."""
    signer = TimestampSigner(salt=FORM_TIMING_SALT)
    issued_at = time.time() - age_seconds
    return signer.sign(f"{issued_at:.3f}:{secrets.token_hex(6)}")


def solve_altcha_challenge(challenge_data: dict | None = None) -> str:
    """Solve an ALTCHA SHA-256 PoW challenge and return the base64 payload string."""
    ch = challenge_data or create_altcha_challenge()
    salt = ch["salt"]
    target = ch["challenge"]
    maxnumber = int(ch["maxnumber"])

    solved_number = None
    for n in range(maxnumber + 1):
        if hashlib.sha256(f"{salt}{n}".encode("utf-8")).hexdigest() == target:
            solved_number = n
            break
    assert solved_number is not None, "Failed to solve ALTCHA challenge within maxnumber"

    solution = {
        "algorithm": ch["algorithm"],
        "challenge": target,
        "number": solved_number,
        "salt": salt,
        "signature": ch["signature"],
    }
    return base64.b64encode(json.dumps(solution).encode("utf-8")).decode("ascii")


def synthesize_organ_chord_wav(dest_path: Path, duration_sec: float = 4.0) -> Path:
    """Synthesize a valid stereo 44.1 kHz organ C-major chord WAV using ffmpeg."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Mix 4 organ-like harmonics/notes (C3 130.81Hz, C4 261.63Hz, E4 329.63Hz, G4 392.00Hz)
    filter_expr = (
        f"sine=frequency=130.81:duration={duration_sec}:sample_rate=44100[s1];"
        f"sine=frequency=261.63:duration={duration_sec}:sample_rate=44100[s2];"
        f"sine=frequency=329.63:duration={duration_sec}:sample_rate=44100[s3];"
        f"sine=frequency=392.00:duration={duration_sec}:sample_rate=44100[s4];"
        "[s1][s2][s3][s4]amix=inputs=4:normalize=0,"
        "volume=0.22,"
        "aformat=sample_fmts=s16:channel_layouts=stereo"
    )
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-filter_complex",
        filter_expr,
        "-c:a",
        "pcm_s16le",
        str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
    assert proc.returncode == 0, f"ffmpeg organ chord synthesis failed: {proc.stderr}"
    assert dest.is_file() and dest.stat().st_size > 1000
    return dest


def synthesize_silent_wav(dest_path: Path, duration_sec: float = 4.0) -> Path:
    """Synthesize a valid stereo 44.1 kHz pure-silence WAV using ffmpeg."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"anullsrc=r=44100:cl=stereo",
        "-t",
        str(duration_sec),
        "-c:a",
        "pcm_s16le",
        str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
    assert proc.returncode == 0, f"ffmpeg silent wav synthesis failed: {proc.stderr}"
    assert dest.is_file() and dest.stat().st_size > 1000
    return dest


@pytest.fixture
def organ_chord_wav(tmp_path) -> Path:
    """Provide a freshly synthesized 4-second organ-chord WAV file."""
    return synthesize_organ_chord_wav(tmp_path / "organ_chord.wav", duration_sec=4.0)


@pytest.fixture
def silent_wav(tmp_path) -> Path:
    """Provide a freshly synthesized 4-second pure-silence WAV file."""
    return synthesize_silent_wav(tmp_path / "silent_spam.wav", duration_sec=4.0)


@pytest.fixture
def site_config(db) -> SiteConfig:
    """Return the singleton SiteConfig with clean test defaults."""
    cfg = SiteConfig.get_solo()
    cfg.enable_aac_fallback = True
    cfg.archive_lossless_flac = True
    cfg.delete_raw_after_cold_archive = True
    cfg.hold_tl0_uploads_for_mod = False
    cfg.hold_tl0_posts_for_mod = False
    cfg.maintenance_mode = False
    cfg.save()
    return cfg


@pytest.fixture
def user_factory(db):
    """Factory fixture to create custom accounts.User instances."""

    def _create(
        username: str = "organist",
        email: str | None = None,
        password: str = "OrgelKunst!2026",
        role: str = User.ROLE_USER,
        trust_level: int = 1,
        is_staff: bool = False,
        is_superuser: bool = False,
        **extra,
    ) -> User:
        if email is None:
            email = f"{username}@example.org"
        return User.objects.create_user(
            username=username,
            email=email,
            password=password,
            role=role,
            trust_level=trust_level,
            is_staff=is_staff,
            is_superuser=is_superuser,
            **extra,
        )

    return _create
