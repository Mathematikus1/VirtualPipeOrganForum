"""FFmpeg & FFprobe audio inspection, loudness metering, waveform, and transcoding utilities.

Important classical/organ audio policy:
  - Loudness (LUFS) and True Peak are MEASURED ONLY — dynamic range compression
    or peak-limiting is NEVER applied to organ recordings!
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import sys
import threading
from array import array
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings

CHUNK_SIZE = 64 * 1024

# Strict audio processing security limits
MAX_AUDIO_DURATION_SEC = 10800  # 3 hours
MAX_AUDIO_CHANNELS = 8
MAX_SAMPLE_RATE = 192000
MAX_WAVEFORM_PCM_BYTES = 128 * 1024 * 1024
MAX_TRANSCODE_OUTPUT_BYTES = 512 * 1024 * 1024

ALLOWED_AUDIO_FORMATS = frozenset(
    {
        "wav",
        "flac",
        "aiff",
        "mp3",
        "ogg",
        "matroska",
        "webm",
        "mov",
        "mp4",
        "m4a",
        "3gp",
        "3g2",
        "mj2",
        "asf",
        "wv",
        "aac",
        "caf",
        "au",
        "opus",
    }
)

DANGEROUS_DEMUXERS = frozenset(
    {
        "hls",
        "applehttp",
        "concat",
        "sdp",
        "rtp",
        "rtsp",
        "tty",
        "image2",
        "mjpeg",
        "gif",
    }
)

LOSSLESS_CODECS = frozenset(
    {
        "flac",
        "alac",
        "wavpack",
        "ape",
        "tta",
        "tak",
        "mlp",
        "truehd",
        "shorten",
    }
)

_MAX_VOLUME_RE = re.compile(r"max_volume:\s*([-+]?\d+(?:\.\d+)?)\s*dB", re.IGNORECASE)
_LUFS_SUMMARY_I_RE = re.compile(
    r"Integrated loudness:.*?I:\s*([-+]?\d+(?:\.\d+)?|-?inf)\s*LUFS",
    re.DOTALL | re.IGNORECASE,
)
_LUFS_SUMMARY_PEAK_RE = re.compile(
    r"True peak:.*?Peak:\s*([-+]?\d+(?:\.\d+)?|-?inf)\s*dBFS",
    re.DOTALL | re.IGNORECASE,
)


class FFmpegError(Exception):
    """Raised when an ffmpeg/ffprobe invocation fails."""


class InvalidAudioError(FFmpegError):
    """Raised when an input file has no valid audio stream or zero duration."""


@dataclass(frozen=True)
class AudioProbeResult:
    """Structured audio metadata returned by ffprobe."""

    duration_sec: float
    codec_name: str
    sample_rate: int
    channels: int
    bit_rate: int
    is_lossless: bool
    tags: dict[str, str] = field(default_factory=dict)


def _ffmpeg_bin() -> str:
    return getattr(settings, "FFMPEG_BIN", "ffmpeg")


def _ffprobe_bin() -> str:
    return getattr(settings, "FFPROBE_BIN", "ffprobe")


def _parse_float(value: object, default: float = 0.0) -> float:
    try:
        parsed = float(value)  # type: ignore[arg-type]
        if not math.isfinite(parsed):
            return default
        return parsed
    except (TypeError, ValueError, OverflowError):
        return default


def _parse_int(value: object, default: int = 0) -> int:
    try:
        parsed = float(value)  # type: ignore[arg-type]
        if not math.isfinite(parsed):
            return default
        return int(parsed)
    except (TypeError, ValueError, OverflowError):
        return default


def _is_lossless_codec(codec_name: str) -> bool:
    lower = codec_name.lower()
    return lower.startswith("pcm_") or lower in LOSSLESS_CODECS


def _safe_file_input(src_path: Path) -> str:
    """Validate a local audio file path and prefix with ``file:`` to prevent option/protocol injection."""
    src = Path(src_path)
    if src.is_symlink():
        raise InvalidAudioError(f"Symlink audio input is not allowed: {src}")
    if not src.exists() or not src.is_file():
        raise InvalidAudioError(f"Audio file not found: {src}")
    resolved = src.resolve()
    if resolved.is_symlink() or not resolved.is_file():
        raise InvalidAudioError(f"Invalid audio file path: {src}")
    return f"file:{resolved}"


def probe_audio(src_path: Path, timeout: int = 60) -> AudioProbeResult:
    """Inspect an audio file with ffprobe and validate that it contains playable audio."""
    input_arg = _safe_file_input(src_path)

    cmd = [
        _ffprobe_bin(),
        "-v",
        "quiet",
        "-protocol_whitelist",
        "file",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        input_arg,
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise InvalidAudioError(f"ffprobe timed out after {timeout}s") from exc
    except OSError as exc:
        raise FFmpegError(f"Failed to execute ffprobe: {exc}") from exc

    if proc.returncode != 0:
        raise InvalidAudioError(
            f"ffprobe failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise InvalidAudioError(f"Invalid ffprobe JSON output: {exc}") from exc

    fmt = data.get("format") or {}
    format_name_raw = str(fmt.get("format_name") or "").lower()
    format_tokens = {tok.strip() for tok in format_name_raw.split(",") if tok.strip()}
    if not format_tokens:
        raise InvalidAudioError("Unrecognized or empty container format")
    dangerous_hits = format_tokens & DANGEROUS_DEMUXERS
    if dangerous_hits:
        raise InvalidAudioError(
            f"Disallowed container demuxer(s): {', '.join(sorted(dangerous_hits))}"
        )
    if not (format_tokens & ALLOWED_AUDIO_FORMATS):
        raise InvalidAudioError(
            f"Unsupported audio container format: {format_name_raw!r}"
        )

    streams = data.get("streams") or []
    audio_stream = next(
        (s for s in streams if s.get("codec_type") == "audio"),
        None,
    )
    if audio_stream is None:
        raise InvalidAudioError("No audio stream found in uploaded file")

    duration_sec = _parse_float(audio_stream.get("duration"), 0.0)
    if duration_sec <= 0.0:
        duration_sec = _parse_float(fmt.get("duration"), 0.0)
    if duration_sec <= 0.0:
        raise InvalidAudioError("Audio duration is zero or unreadable")
    if duration_sec > MAX_AUDIO_DURATION_SEC:
        raise InvalidAudioError(
            f"Audio duration ({duration_sec:.1f}s) exceeds maximum allowed ({MAX_AUDIO_DURATION_SEC}s)"
        )

    codec_name = str(audio_stream.get("codec_name") or "unknown").lower()
    sample_rate = _parse_int(audio_stream.get("sample_rate"), 0)
    channels = _parse_int(audio_stream.get("channels"), 0)
    if channels < 0 or channels > MAX_AUDIO_CHANNELS:
        raise InvalidAudioError(
            f"Audio channel count ({channels}) exceeds maximum allowed ({MAX_AUDIO_CHANNELS})"
        )
    if sample_rate < 0 or sample_rate > MAX_SAMPLE_RATE:
        raise InvalidAudioError(
            f"Audio sample rate ({sample_rate} Hz) exceeds maximum allowed ({MAX_SAMPLE_RATE} Hz)"
        )

    bit_rate = _parse_int(audio_stream.get("bit_rate"), 0) or _parse_int(
        fmt.get("bit_rate"), 0
    )

    tags: dict[str, str] = {}
    for source_tags in (fmt.get("tags") or {}, audio_stream.get("tags") or {}):
        if isinstance(source_tags, dict):
            for k, v in source_tags.items():
                tags[str(k)] = str(v)

    return AudioProbeResult(
        duration_sec=duration_sec,
        codec_name=codec_name,
        sample_rate=sample_rate,
        channels=channels,
        bit_rate=bit_rate,
        is_lossless=_is_lossless_codec(codec_name),
        tags=tags,
    )


def check_not_silent(
    src_path: Path,
    min_duration_sec: float = 2.0,
    silence_threshold_db: float = -70.0,
    timeout: int = 300,
) -> tuple[bool, float]:
    """Detect blank/silent or ultra-short spam audio via ffmpeg volumedetect.

    Returns ``(is_valid_non_silent, max_volume_db)``.
    """
    probe = probe_audio(src_path)
    input_arg = _safe_file_input(src_path)

    cmd = [
        _ffmpeg_bin(),
        "-nostdin",
        "-hide_banner",
        "-protocol_whitelist",
        "file",
        "-i",
        input_arg,
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-t",
        str(MAX_AUDIO_DURATION_SEC),
        "-af",
        "volumedetect",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegError(f"volumedetect timed out after {timeout}s") from exc
    except OSError as exc:
        raise FFmpegError(f"Failed to execute ffmpeg: {exc}") from exc

    if proc.returncode != 0:
        raise FFmpegError(
            f"ffmpeg volumedetect failed (exit {proc.returncode}): {proc.stderr[-500:]}"
        )

    match = _MAX_VOLUME_RE.search(proc.stderr or "")
    if not match:
        return False, -91.0

    max_vol_db = _parse_float(match.group(1), -91.0)
    if probe.duration_sec < min_duration_sec:
        return False, max_vol_db
    if max_vol_db <= silence_threshold_db:
        return False, max_vol_db
    return True, max_vol_db


def measure_lufs(
    src_path: Path,
    timeout: int = 600,
) -> tuple[float | None, float | None]:
    """Measure EBU R128 integrated loudness (LUFS) and True Peak (dBFS) without modifying audio."""
    input_arg = _safe_file_input(src_path)
    cmd = [
        _ffmpeg_bin(),
        "-nostdin",
        "-hide_banner",
        "-protocol_whitelist",
        "file",
        "-i",
        input_arg,
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-t",
        str(MAX_AUDIO_DURATION_SEC),
        "-af",
        "ebur128=peak=true",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegError(f"ebur128 loudness scan timed out after {timeout}s") from exc
    except OSError as exc:
        raise FFmpegError(f"Failed to execute ffmpeg: {exc}") from exc

    if proc.returncode != 0:
        raise FFmpegError(
            f"ffmpeg ebur128 failed (exit {proc.returncode}): {proc.stderr[-500:]}"
        )

    stderr = proc.stderr or ""
    integrated_lufs: float | None = None
    true_peak_db: float | None = None

    i_matches = list(_LUFS_SUMMARY_I_RE.finditer(stderr))
    if i_matches:
        raw_i = i_matches[-1].group(1)
        if "inf" not in raw_i.lower():
            integrated_lufs = round(float(raw_i), 2)

    p_matches = list(_LUFS_SUMMARY_PEAK_RE.finditer(stderr))
    if p_matches:
        raw_p = p_matches[-1].group(1)
        if "inf" not in raw_p.lower():
            true_peak_db = round(float(raw_p), 2)

    return integrated_lufs, true_peak_db


def _run_encode(cmd: list[str], dst_path: Path, timeout: int = 1800) -> Path:
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        dst.unlink(missing_ok=True)
        raise FFmpegError(f"ffmpeg encode timed out after {timeout}s") from exc
    except OSError as exc:
        dst.unlink(missing_ok=True)
        raise FFmpegError(f"Failed to execute ffmpeg: {exc}") from exc

    if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        dst.unlink(missing_ok=True)
        raise FFmpegError(
            f"ffmpeg encode failed (exit {proc.returncode}): {proc.stderr[-800:]}"
        )
    return dst


def encode_opus_webm(
    src_path: Path,
    dst_path: Path,
    bitrate_kbps: int = 192,
    threads: int = 1,
    timeout: int = 1800,
) -> Path:
    """Transcode source audio to transparent VBR Opus inside a WebM container."""
    input_arg = _safe_file_input(src_path)
    cmd = [
        _ffmpeg_bin(),
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file",
        "-threads",
        str(max(1, int(threads))),
        "-i",
        input_arg,
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-t",
        str(MAX_AUDIO_DURATION_SEC),
        "-fs",
        str(MAX_TRANSCODE_OUTPUT_BYTES),
        "-c:a",
        "libopus",
        "-b:a",
        f"{int(bitrate_kbps)}k",
        "-vbr",
        "on",
        "-application",
        "audio",
        "-f",
        "webm",
        str(dst_path),
    ]
    return _run_encode(cmd, dst_path, timeout=timeout)


def encode_aac_m4a(
    src_path: Path,
    dst_path: Path,
    bitrate_kbps: int = 256,
    threads: int = 1,
    timeout: int = 1800,
) -> Path:
    """Transcode source audio to AAC inside a faststart M4A/MP4 container for Safari/iOS fallback."""
    input_arg = _safe_file_input(src_path)
    cmd = [
        _ffmpeg_bin(),
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file",
        "-threads",
        str(max(1, int(threads))),
        "-i",
        input_arg,
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-t",
        str(MAX_AUDIO_DURATION_SEC),
        "-fs",
        str(MAX_TRANSCODE_OUTPUT_BYTES),
        "-c:a",
        "aac",
        "-b:a",
        f"{int(bitrate_kbps)}k",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(dst_path),
    ]
    return _run_encode(cmd, dst_path, timeout=timeout)


def encode_lossless_flac(
    src_path: Path,
    dst_path: Path,
    threads: int = 1,
    timeout: int = 1800,
) -> Path:
    """Transcode lossless audio (WAV/PCM/AIFF/ALAC/FLAC) to compression-level-8 FLAC."""
    input_arg = _safe_file_input(src_path)
    cmd = [
        _ffmpeg_bin(),
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file",
        "-threads",
        str(max(1, int(threads))),
        "-i",
        input_arg,
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-t",
        str(MAX_AUDIO_DURATION_SEC),
        "-fs",
        str(MAX_TRANSCODE_OUTPUT_BYTES),
        "-c:a",
        "flac",
        "-compression_level",
        "8",
        "-f",
        "flac",
        str(dst_path),
    ]
    return _run_encode(cmd, dst_path, timeout=timeout)


def _compact_fine_peaks(peaks: list[float]) -> list[float]:
    """Halve the fine peak buffer by taking the max of adjacent pairs."""
    compacted: list[float] = []
    n = len(peaks)
    for idx in range(0, n, 2):
        if idx + 1 < n:
            a = peaks[idx]
            b = peaks[idx + 1]
            compacted.append(a if a >= b else b)
        else:
            compacted.append(peaks[idx])
    return compacted


def extract_waveform_peaks(
    src_path: Path,
    num_bars: int = 400,
    timeout: int = 300,
) -> list[float]:
    """Extract ``num_bars`` normalized 0.0..1.0 waveform peak amplitudes via pure Python array('f')."""
    if num_bars <= 0:
        return []

    input_arg = _safe_file_input(src_path)

    # Probe duration to choose a fine-grained streaming bucket size (keeps RAM < 1 MB even for long works)
    try:
        probe = probe_audio(src_path)
        est_samples = max(num_bars, int(probe.duration_sec * 8000))
    except FFmpegError:
        est_samples = num_bars * 100

    # Cap fine_peaks strictly to prevent OOM if container headers spoof a tiny duration
    max_fine_peaks = max(16, num_bars * 16)
    fine_step = max(1, est_samples // max_fine_peaks)

    cmd = [
        _ffmpeg_bin(),
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-i",
        input_arg,
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-t",
        str(MAX_AUDIO_DURATION_SEC),
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "f32le",
        "pipe:1",
    ]

    fine_peaks: list[float] = []
    bucket_peak = 0.0
    bucket_count = 0
    leftover = b""
    total_bytes = 0
    timed_out = False

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise FFmpegError(f"Failed to execute ffmpeg: {exc}") from exc

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass

    watchdog = threading.Timer(timeout, _on_timeout)
    watchdog.daemon = True
    watchdog.start()

    try:
        assert proc.stdout is not None
        while True:
            raw = proc.stdout.read(CHUNK_SIZE)
            if not raw:
                break
            total_bytes += len(raw)
            if total_bytes > MAX_WAVEFORM_PCM_BYTES:
                proc.kill()
                proc.wait()
                raise FFmpegError(
                    f"Waveform extraction exceeded maximum PCM byte limit ({MAX_WAVEFORM_PCM_BYTES} bytes)"
                )

            buf = leftover + raw
            aligned_len = len(buf) - (len(buf) % 4)
            leftover = buf[aligned_len:]
            if aligned_len == 0:
                continue

            samples = array("f")
            samples.frombytes(buf[:aligned_len])
            if sys.byteorder == "big":
                samples.byteswap()

            idx = 0
            n = len(samples)
            while idx < n:
                need = fine_step - bucket_count
                end = min(n, idx + need)
                local_max = bucket_peak
                for s in samples[idx:end]:
                    if not math.isfinite(s):
                        continue
                    val = -s if s < 0.0 else s
                    if val > local_max:
                        local_max = val
                bucket_count += end - idx
                bucket_peak = local_max
                if bucket_count >= fine_step:
                    fine_peaks.append(bucket_peak)
                    bucket_peak = 0.0
                    bucket_count = 0
                    if len(fine_peaks) >= max_fine_peaks:
                        fine_peaks = _compact_fine_peaks(fine_peaks)
                        fine_step *= 2
                idx = end

        if bucket_count > 0:
            fine_peaks.append(bucket_peak)
            if len(fine_peaks) > max_fine_peaks:
                fine_peaks = _compact_fine_peaks(fine_peaks)

        proc.wait(timeout=max(1, int(timeout)))
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.wait()
        raise FFmpegError(f"Waveform extraction timed out after {timeout}s") from exc
    except BaseException:
        try:
            proc.kill()
            proc.wait()
        except OSError:
            pass
        raise
    finally:
        watchdog.cancel()
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

    if timed_out:
        raise FFmpegError(f"Waveform extraction timed out after {timeout}s")

    if proc.returncode != 0:
        raise FFmpegError(f"Waveform extraction failed (exit {proc.returncode})")

    if not fine_peaks:
        return [0.0] * num_bars

    # Reduce or expand fine_peaks into exactly num_bars bars
    total_fine = len(fine_peaks)
    bars: list[float] = []
    if total_fine >= num_bars:
        for i in range(num_bars):
            start = (i * total_fine) // num_bars
            end = ((i + 1) * total_fine) // num_bars
            if end <= start:
                end = start + 1
            bars.append(max(fine_peaks[start:end]))
    else:
        for i in range(num_bars):
            src_idx = min(total_fine - 1, (i * total_fine) // num_bars)
            bars.append(fine_peaks[src_idx])

    max_peak = max(bars) if bars else 0.0
    if max_peak <= 0.0:
        return [0.0] * num_bars

    return [round(min(1.0, val / max_peak), 4) for val in bars]


def sha256_file(path: Path) -> str:
    """Compute lowercase hexadecimal SHA-256 checksum of a file in 64 KiB chunks."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()
