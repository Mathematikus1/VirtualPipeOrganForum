/**
 * Persistent global Audio Player controller (window.VPOPlayer).
 * - Survives soft SPA navigation inside <main id="app-content">
 * - Interactive <canvas> waveform scrubber
 * - Optional linear ReplayGain (-18 LUFS target, clamped [-12, +12] dB, zero compression)
 * - Cumulative 30-second play count beacon to POST /recordings/<id>/play/
 * - Syncs [data-play-track] buttons across DOM updates
 */
(function () {
  "use strict";

  const TARGET_LUFS = -18.0;
  const MIN_GAIN_DB = -12.0;
  const MAX_GAIN_DB = 12.0;
  const PLAY_COUNT_THRESHOLD_SEC = 30.0;

  function getCookie(name) {
    const cookies = document.cookie ? document.cookie.split(";") : [];
    for (let i = 0; i < cookies.length; i++) {
      const part = cookies[i].trim();
      if (part.startsWith(name + "=")) {
        return decodeURIComponent(part.slice(name.length + 1));
      }
    }
    return "";
  }

  function formatTime(sec) {
    if (!isFinite(sec) || sec < 0) return "0:00";
    const total = Math.floor(sec);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) {
      return h + ":" + String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
    }
    return m + ":" + String(s).padStart(2, "0");
  }

  function clamp(val, min, max) {
    return Math.min(max, Math.max(min, val));
  }

  function generateFallbackPeaks(seedStr, count) {
    let hash = 2166136261;
    const str = String(seedStr || "virtual-pipe-organ");
    for (let i = 0; i < str.length; i++) {
      hash ^= str.charCodeAt(i);
      hash = Math.imul(hash, 16777619);
    }
    const peaks = [];
    for (let i = 0; i < count; i++) {
      hash ^= hash << 13;
      hash ^= hash >>> 17;
      hash ^= hash << 5;
      const rand = ((hash >>> 0) % 1000) / 1000;
      const env = Math.sin((i / count) * Math.PI) * 0.45 + 0.55;
      peaks.push(clamp(0.18 + rand * 0.72 * env, 0.12, 0.96));
    }
    return peaks;
  }

  function normalizePeaks(rawPeaks, seedStr) {
    if (Array.isArray(rawPeaks) && rawPeaks.length > 0) {
      let maxVal = 0;
      const nums = rawPeaks.map(function (v) {
        const n = Math.abs(Number(v) || 0);
        if (n > maxVal) maxVal = n;
        return n;
      });
      if (maxVal > 0) {
        return nums.map(function (n) {
          return clamp(n / maxVal, 0.08, 1.0);
        });
      }
    }
    return generateFallbackPeaks(seedStr, 96);
  }

  const state = {
    track: null,
    peaks: [],
    usingFallbackUrl: false,
    replayGainEnabled: localStorage.getItem("vpo_replaygain") === "1",
    volume: clamp(parseFloat(localStorage.getItem("vpo_volume") || "0.9"), 0, 1),
    cumulativePlayedSec: 0,
    lastTimeUpdate: null,
    playBeaconSent: false,
    audioCtx: null,
    sourceNode: null,
    gainNode: null,
    isScrubbing: false,
  };

  let els = {};

  function bindElements() {
    els = {
      bar: document.getElementById("vpo-player"),
      audio: document.getElementById("vpo-audio"),
      toggleBtn: document.getElementById("vpo-player-toggle"),
      icon: document.getElementById("vpo-player-icon"),
      title: document.getElementById("vpo-player-title"),
      meta: document.getElementById("vpo-player-meta"),
      canvas: document.getElementById("vpo-waveform"),
      timeCurrent: document.getElementById("vpo-time-current"),
      timeDuration: document.getElementById("vpo-time-duration"),
      rgBtn: document.getElementById("vpo-rg-toggle"),
      volume: document.getElementById("vpo-volume"),
      downloadLink: document.getElementById("vpo-download-link"),
    };
  }

  function ensureAudioGraph() {
    if (state.audioCtx || !els.audio) return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    try {
      state.audioCtx = new AudioCtx();
      state.sourceNode = state.audioCtx.createMediaElementSource(els.audio);
      state.gainNode = state.audioCtx.createGain();
      state.sourceNode.connect(state.gainNode);
      state.gainNode.connect(state.audioCtx.destination);
      applyGainAndVolume();
    } catch (_err) {
      // Fallback cleanly to plain HTMLAudioElement playback if WebAudio is blocked
      state.audioCtx = null;
      state.sourceNode = null;
      state.gainNode = null;
    }
  }

  function computeReplayGainDb() {
    if (!state.replayGainEnabled || !state.track) return 0;
    const lufs = Number(state.track.lufs);
    if (!isFinite(lufs) || lufs === 0) return 0;
    return clamp(TARGET_LUFS - lufs, MIN_GAIN_DB, MAX_GAIN_DB);
  }

  function applyGainAndVolume() {
    if (!els.audio) return;
    const gainDb = computeReplayGainDb();
    const linearGain = Math.pow(10, gainDb / 20);

    if (state.gainNode && state.audioCtx) {
      els.audio.volume = 1.0;
      const targetGain = clamp(state.volume * linearGain, 0, 4.0);
      state.gainNode.gain.setTargetAtTime(targetGain, state.audioCtx.currentTime, 0.02);
    } else {
      els.audio.volume = clamp(state.volume * Math.min(linearGain, 1.0), 0, 1);
    }

    if (els.rgBtn) {
      els.rgBtn.classList.toggle("is-active", state.replayGainEnabled);
      els.rgBtn.setAttribute("aria-pressed", state.replayGainEnabled ? "true" : "false");
      if (state.replayGainEnabled && state.track && isFinite(Number(state.track.lufs))) {
        const sign = gainDb >= 0 ? "+" : "";
        els.rgBtn.textContent = "RG " + sign + gainDb.toFixed(1) + "dB";
      } else {
        els.rgBtn.textContent = "RG";
      }
    }
  }

  function drawWaveform() {
    const canvas = els.canvas;
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const width = Math.max(120, Math.floor(rect.width || canvas.width));
    const height = Math.max(32, Math.floor(rect.height || 44));

    if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
    }

    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, width, height);

    const peaks = state.peaks.length ? state.peaks : generateFallbackPeaks("idle", 80);
    const barCount = Math.min(peaks.length, Math.max(32, Math.floor(width / 4)));
    const step = peaks.length / barCount;
    const gap = 1.5;
    const barWidth = Math.max(1.5, width / barCount - gap);

    const duration = els.audio && isFinite(els.audio.duration) ? els.audio.duration : 0;
    const progress = duration > 0 ? clamp(els.audio.currentTime / duration, 0, 1) : 0;
    const playheadX = progress * width;

    for (let i = 0; i < barCount; i++) {
      const peakIdx = Math.min(peaks.length - 1, Math.floor(i * step));
      const amp = clamp(peaks[peakIdx], 0.08, 1.0);
      const barH = Math.max(3, amp * (height - 8));
      const x = i * (barWidth + gap);
      const y = (height - barH) / 2;

      ctx.fillStyle = x + barWidth <= playheadX ? "#c65d68" : "#57534e";
      ctx.fillRect(x, y, barWidth, barH);
    }

    if (duration > 0) {
      ctx.fillStyle = "#b4833e";
      ctx.fillRect(Math.max(0, playheadX - 1), 2, 2, height - 4);
    }

    ctx.restore();
  }

  function seekToClientX(clientX) {
    if (!els.canvas || !els.audio || !isFinite(els.audio.duration) || els.audio.duration <= 0) {
      return;
    }
    const rect = els.canvas.getBoundingClientRect();
    const ratio = clamp((clientX - rect.left) / rect.width, 0, 1);
    els.audio.currentTime = ratio * els.audio.duration;
    state.lastTimeUpdate = els.audio.currentTime;
    if (els.timeCurrent) els.timeCurrent.textContent = formatTime(els.audio.currentTime);
    drawWaveform();
  }

  function sendPlayBeacon(trackId) {
    if (!trackId) return;
    const url = "/recordings/" + encodeURIComponent(trackId) + "/play/";
    const csrf = getCookie("csrftoken");
    fetch(url, {
      method: "POST",
      credentials: "same-origin",
      keepalive: true,
      headers: {
        "X-CSRFToken": csrf,
        "X-Requested-With": "XMLHttpRequest",
      },
    }).catch(function () {
      // Non-critical telemetry failure
    });
  }

  function updatePlayButtonIcon() {
    if (!els.icon || !els.audio) return;
    const isPlaying = !els.audio.paused && !els.audio.ended;
    els.icon.innerHTML = isPlaying ? "&#10074;&#10074;" : "&#9654;";
    if (els.toggleBtn) {
      els.toggleBtn.setAttribute("aria-label", isPlaying ? "Pause" : "Play");
    }
    syncButtons();
  }

  function syncButtons() {
    const activeId = state.track ? String(state.track.id) : null;
    const isPlaying = Boolean(els.audio && !els.audio.paused && !els.audio.ended);
    const buttons = document.querySelectorAll("[data-play-track]");

    buttons.forEach(function (btn) {
      const btnId = btn.dataset.trackId || (btn.dataset.playTrack !== "" ? btn.dataset.playTrack : "");
      const isCurrent = Boolean(activeId && btnId && String(btnId) === activeId);
      const playingThis = isCurrent && isPlaying;

      btn.classList.toggle("is-playing", playingThis);
      btn.setAttribute("aria-pressed", playingThis ? "true" : "false");

      const iconTarget = btn.querySelector("[data-play-icon]") || btn;
      if (btn.dataset.keepLabel !== "true") {
        if (iconTarget === btn && btn.textContent.trim().length <= 3) {
          btn.innerHTML = playingThis ? "&#10074;&#10074;" : "&#9654;";
        } else if (iconTarget !== btn) {
          iconTarget.innerHTML = playingThis ? "&#10074;&#10074;" : "&#9654;";
        }
      }
    });
  }

  function playTrack(track) {
    if (!track || !track.url || !els.audio) return;

    const sameTrack = state.track && String(state.track.id) === String(track.id);
    if (sameTrack) {
      togglePlayPause();
      return;
    }

    state.track = {
      id: String(track.id || ""),
      title: track.title || "Untitled Recording",
      composer: track.composer || "",
      organ: track.organ || "",
      url: track.url,
      fallbackUrl: track.fallbackUrl || "",
      downloadUrl: track.downloadUrl || track.url,
      allowDownload: Boolean(track.allowDownload),
      lufs: track.lufs !== undefined && track.lufs !== null && track.lufs !== "" ? Number(track.lufs) : null,
      detailUrl: track.detailUrl || "#",
    };
    state.peaks = normalizePeaks(track.peaks, state.track.id || state.track.title);
    state.usingFallbackUrl = false;
    state.cumulativePlayedSec = 0;
    state.lastTimeUpdate = 0;
    state.playBeaconSent = false;

    if (els.bar) {
      els.bar.classList.remove("is-hidden");
      document.body.classList.add("has-player");
    }

    if (els.title) {
      els.title.textContent = state.track.title;
      els.title.href = state.track.detailUrl || "#";
    }

    if (els.meta) {
      const parts = [];
      if (state.track.composer) parts.push(state.track.composer);
      if (state.track.organ) parts.push(state.track.organ);
      els.meta.textContent = parts.join(" · ");
    }

    if (els.downloadLink) {
      if (state.track.allowDownload && state.track.downloadUrl) {
        els.downloadLink.href = state.track.downloadUrl;
        els.downloadLink.classList.remove("is-hidden");
      } else {
        els.downloadLink.classList.add("is-hidden");
      }
    }

    if (els.timeCurrent) els.timeCurrent.textContent = "0:00";
    if (els.timeDuration) els.timeDuration.textContent = "0:00";

    ensureAudioGraph();
    if (state.audioCtx && state.audioCtx.state === "suspended") {
      state.audioCtx.resume().catch(function () {});
    }

    els.audio.src = state.track.url;
    els.audio.load();
    applyGainAndVolume();
    drawWaveform();

    const playPromise = els.audio.play();
    if (playPromise && typeof playPromise.catch === "function") {
      playPromise.catch(function () {
        updatePlayButtonIcon();
      });
    }
    updatePlayButtonIcon();
  }

  function togglePlayPause() {
    if (!els.audio || !state.track) return;
    if (state.audioCtx && state.audioCtx.state === "suspended") {
      state.audioCtx.resume().catch(function () {});
    }
    if (els.audio.paused) {
      els.audio.play().catch(function () {});
    } else {
      els.audio.pause();
    }
  }

  function extractTrackFromElement(el) {
    if (el.dataset.trackJson) {
      try {
        return JSON.parse(el.dataset.trackJson);
      } catch (_err) {
        // Fallback to discrete attributes
      }
    }
    let peaks = null;
    if (el.dataset.trackPeaks) {
      try {
        peaks = JSON.parse(el.dataset.trackPeaks);
      } catch (_err) {
        peaks = null;
      }
    }
    return {
      id: el.dataset.trackId || el.dataset.playTrack || "",
      title: el.dataset.trackTitle || "Untitled Recording",
      composer: el.dataset.trackComposer || "",
      organ: el.dataset.trackOrgan || "",
      url: el.dataset.trackUrl || "",
      fallbackUrl: el.dataset.trackFallbackUrl || "",
      downloadUrl: el.dataset.trackDownloadUrl || "",
      allowDownload: el.dataset.trackAllowDownload === "true" || el.dataset.trackAllowDownload === "1",
      lufs: el.dataset.trackLufs !== undefined && el.dataset.trackLufs !== "" ? Number(el.dataset.trackLufs) : null,
      peaks: peaks,
      detailUrl: el.dataset.trackDetailUrl || "#",
    };
  }

  function setupListeners() {
    if (!els.audio) return;

    if (els.volume) {
      els.volume.value = String(state.volume);
      els.volume.addEventListener("input", function () {
        state.volume = clamp(parseFloat(els.volume.value), 0, 1);
        localStorage.setItem("vpo_volume", String(state.volume));
        applyGainAndVolume();
      });
    }

    if (els.toggleBtn) {
      els.toggleBtn.addEventListener("click", togglePlayPause);
    }

    if (els.rgBtn) {
      els.rgBtn.addEventListener("click", function () {
        state.replayGainEnabled = !state.replayGainEnabled;
        localStorage.setItem("vpo_replaygain", state.replayGainEnabled ? "1" : "0");
        ensureAudioGraph();
        applyGainAndVolume();
      });
      applyGainAndVolume();
    }

    if (els.canvas) {
      els.canvas.addEventListener("pointerdown", function (e) {
        state.isScrubbing = true;
        els.canvas.setPointerCapture(e.pointerId);
        seekToClientX(e.clientX);
      });
      els.canvas.addEventListener("pointermove", function (e) {
        if (state.isScrubbing) seekToClientX(e.clientX);
      });
      els.canvas.addEventListener("pointerup", function () {
        state.isScrubbing = false;
      });
      els.canvas.addEventListener("pointercancel", function () {
        state.isScrubbing = false;
      });
    }

    els.audio.addEventListener("loadedmetadata", function () {
      if (els.timeDuration) els.timeDuration.textContent = formatTime(els.audio.duration);
      drawWaveform();
    });

    els.audio.addEventListener("play", function () {
      state.lastTimeUpdate = els.audio.currentTime;
      updatePlayButtonIcon();
    });

    els.audio.addEventListener("pause", updatePlayButtonIcon);
    els.audio.addEventListener("ended", updatePlayButtonIcon);

    els.audio.addEventListener("timeupdate", function () {
      const now = els.audio.currentTime;
      if (els.timeCurrent) els.timeCurrent.textContent = formatTime(now);
      drawWaveform();

      if (!els.audio.paused && state.track && !state.playBeaconSent) {
        if (state.lastTimeUpdate !== null) {
          const delta = now - state.lastTimeUpdate;
          if (delta > 0 && delta < 1.5) {
            state.cumulativePlayedSec += delta;
          }
        }
        state.lastTimeUpdate = now;
        if (state.cumulativePlayedSec >= PLAY_COUNT_THRESHOLD_SEC) {
          state.playBeaconSent = true;
          sendPlayBeacon(state.track.id);
        }
      }
    });

    els.audio.addEventListener("error", function () {
      if (state.track && state.track.fallbackUrl && !state.usingFallbackUrl) {
        state.usingFallbackUrl = true;
        els.audio.src = state.track.fallbackUrl;
        els.audio.load();
        els.audio.play().catch(function () {});
      }
    });

    window.addEventListener("resize", drawWaveform);

    document.addEventListener("click", function (e) {
      const trigger = e.target.closest("[data-play-track]");
      if (!trigger) return;
      e.preventDefault();
      const track = extractTrackFromElement(trigger);
      if (track && track.url) {
        playTrack(track);
      }
    });
  }

  window.VPOPlayer = {
    playTrack: playTrack,
    togglePlayPause: togglePlayPause,
    syncButtons: syncButtons,
    getState: function () {
      return state;
    },
  };

  function init() {
    bindElements();
    setupListeners();
    syncButtons();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
