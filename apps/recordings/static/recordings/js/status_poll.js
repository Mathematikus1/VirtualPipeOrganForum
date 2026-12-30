/**
 * Live status poller for recordings currently in "processing" or "uploading" state.
 * Polls /media-pipeline/jobs/<recording_id>/status/ until published, pending_mod, or failed.
 */
(function () {
  "use strict";

  let activeTimer = null;

  function stopPolling() {
    if (activeTimer !== null) {
      clearTimeout(activeTimer);
      activeTimer = null;
    }
  }

  function startPolling() {
    stopPolling();
    const banner = document.getElementById("vpo-processing-banner");
    if (!banner) return;

    const statusUrl = banner.dataset.statusUrl;
    const labelEl = document.getElementById("vpo-processing-label");
    if (!statusUrl) return;

    async function pollOnce() {
      // Stop if user soft-navigated away from this recording page
      if (!document.getElementById("vpo-processing-banner")) {
        stopPolling();
        return;
      }

      try {
        const resp = await fetch(statusUrl, {
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        });
        if (resp.ok) {
          const data = await resp.json();
          const recStatus = data.recording_status;
          const jobStatus = data.job_status;

          if (recStatus === "published" || recStatus === "pending_mod" || recStatus === "failed") {
            window.location.reload();
            return;
          }

          if (labelEl && jobStatus) {
            labelEl.textContent =
              "Audio pipeline status: " +
              jobStatus +
              (data.attempts ? " (attempt " + data.attempts + ")" : "") +
              " — transcoding Opus/AAC streams, measuring EBU R128 loudness, and verifying lossless cold archive…";
          }
        }
      } catch (_err) {
        // Retry quietly on transient network hiccup
      }

      activeTimer = setTimeout(pollOnce, 2500);
    }

    activeTimer = setTimeout(pollOnce, 2000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startPolling);
  } else {
    startPolling();
  }
  document.addEventListener("vpo:navigate", startPolling);
})();
