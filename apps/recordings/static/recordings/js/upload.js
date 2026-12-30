/**
 * Virtual Pipe Organ Upload Studio — Two-Step Direct-to-Storage Uploader
 *   1. POST /recordings/api/upload/init/ (metadata + anti-spam + optional MIDI/cover)
 *   2. PUT audio bytes directly to UploadTarget (LocalStorage signed endpoint or S3 presigned URL)
 *   3. POST /recordings/api/upload/<id>/complete/ (verifies bytes & enqueues FFmpeg transcode)
 *   4. Navigates to recording detail page for live processing polling
 */
(function () {
  "use strict";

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

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let val = bytes;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return (idx === 0 ? Math.round(val) : val.toFixed(1)) + " " + units[idx];
  }

  function putFileWithProgress(target, file, onProgress) {
    return new Promise(function (resolve, reject) {
      const xhr = new XMLHttpRequest();
      xhr.open(target.method || "PUT", target.url, true);

      const headers = target.headers || {};
      Object.keys(headers).forEach(function (key) {
        if (headers[key]) {
          xhr.setRequestHeader(key, headers[key]);
        }
      });

      xhr.upload.addEventListener("progress", function (evt) {
        if (evt.lengthComputable && typeof onProgress === "function") {
          onProgress(evt.loaded, evt.total);
        }
      });

      xhr.addEventListener("load", function () {
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve();
        } else {
          let msg = "Storage upload failed (HTTP " + xhr.status + ").";
          try {
            const parsed = JSON.parse(xhr.responseText);
            if (parsed && parsed.error) msg = parsed.error;
          } catch (_e) {
            // Non-JSON storage error (e.g., S3 XML)
          }
          reject(new Error(msg));
        }
      });

      xhr.addEventListener("error", function () {
        reject(new Error("Network error while uploading audio file."));
      });

      xhr.addEventListener("abort", function () {
        reject(new Error("Upload was cancelled."));
      });

      xhr.send(file);
    });
  }

  async function submitUpload(event) {
    if (event && typeof event.preventDefault === "function") {
      event.preventDefault();
    }

    const form = document.getElementById("vpo-upload-form");
    if (!form || form.dataset.uploading === "1") return false;

    const audioInput = document.getElementById("id_audio_file");
    const statusBox = document.getElementById("vpo-upload-status");
    const statusText = document.getElementById("vpo-upload-status-text");
    const progressBar = document.getElementById("vpo-upload-progress-bar");
    const errorBox = document.getElementById("vpo-upload-error");
    const submitBtn = document.getElementById("vpo-upload-submit");

    function showError(message) {
      if (errorBox) {
        errorBox.textContent = message;
        errorBox.classList.remove("is-hidden");
      }
      if (statusBox) {
        statusBox.classList.add("is-hidden");
      }
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = "Upload & Process Recording";
      }
      form.dataset.uploading = "0";
    }

    function setProgress(pct, label) {
      if (statusBox) statusBox.classList.remove("is-hidden");
      if (progressBar) progressBar.style.width = Math.min(100, Math.max(0, pct)) + "%";
      if (statusText) statusText.textContent = label;
    }

    if (errorBox) {
      errorBox.classList.add("is-hidden");
      errorBox.textContent = "";
    }

    const audioFile = audioInput && audioInput.files ? audioInput.files[0] : null;
    if (!audioFile) {
      showError("Please choose an audio file to upload.");
      return false;
    }

    const maxBytes = parseInt(form.dataset.maxBytes || "0", 10);
    if (maxBytes > 0 && audioFile.size > maxBytes) {
      showError(
        "Audio file (" +
          formatBytes(audioFile.size) +
          ") exceeds the maximum upload limit (" +
          formatBytes(maxBytes) +
          ")."
      );
      return false;
    }

    const rightsCheckbox = document.getElementById("id_rights_confirmed");
    if (rightsCheckbox && !rightsCheckbox.checked) {
      showError("Please confirm that you hold the rights to publish this recording.");
      return false;
    }

    form.dataset.uploading = "1";
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = "Uploading…";
    }

    try {
      // Step 1: Initialize recording metadata & obtain UploadTarget
      setProgress(5, "Validating metadata and requesting upload slot…");
      const formData = new FormData(form);
      formData.delete("audio_file");
      formData.set("audio_filename", audioFile.name);
      formData.set("audio_size_bytes", String(audioFile.size));
      formData.set("audio_content_type", audioFile.type || "application/octet-stream");

      const initUrl = form.dataset.initUrl || "/recordings/api/upload/init/";
      const csrfToken = getCookie("csrftoken") || (form.querySelector("[name=csrfmiddlewaretoken]") || {}).value || "";

      const initResp = await fetch(initUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "X-CSRFToken": csrfToken,
          "X-Requested-With": "XMLHttpRequest",
          Accept: "application/json",
        },
        body: formData,
      });

      const initData = await initResp.json().catch(function () {
        return null;
      });
      if (!initResp.ok || !initData || !initData.ok) {
        throw new Error(
          (initData && initData.error) || "Upload initialization failed (HTTP " + initResp.status + ")."
        );
      }

      // Step 2: PUT audio directly to hot storage (LocalStorage or S3 presigned URL)
      setProgress(10, "Uploading audio (" + formatBytes(audioFile.size) + ")…");
      await putFileWithProgress(initData.upload_target, audioFile, function (loaded, total) {
        const ratio = total > 0 ? loaded / total : 0;
        const pct = 10 + Math.round(ratio * 80);
        setProgress(
          pct,
          "Uploading audio: " + formatBytes(loaded) + " / " + formatBytes(total) + " (" + Math.round(ratio * 100) + "%)"
        );
      });

      // Step 3: Notify backend to verify bytes and enqueue FFmpeg transcode & archive
      setProgress(94, "Verifying upload and queueing audio pipeline…");
      const completeResp = await fetch(initData.complete_url, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
          "X-Requested-With": "XMLHttpRequest",
          Accept: "application/json",
        },
        body: JSON.stringify({
          object_key: initData.upload_target.object_key,
          original_filename: audioFile.name,
          mime_type: audioFile.type || "",
        }),
      });

      const completeData = await completeResp.json().catch(function () {
        return null;
      });
      if (!completeResp.ok || !completeData || !completeData.ok) {
        throw new Error(
          (completeData && completeData.error) || "Failed to finalize upload (HTTP " + completeResp.status + ")."
        );
      }

      // Step 4: Navigate to recording detail page for live FFmpeg processing status
      setProgress(100, "Upload complete! Redirecting to your recording…");
      window.location.href = completeData.detail_url || initData.detail_url;
      return false;
    } catch (err) {
      showError(err && err.message ? err.message : "Upload failed. Please try again.");
      return false;
    }
  }

  function bindForm() {
    const form = document.getElementById("vpo-upload-form");
    if (!form || form.dataset.bound === "1") return;
    form.dataset.bound = "1";
    form.addEventListener("submit", submitUpload);

    const audioInput = document.getElementById("id_audio_file");
    const audioInfo = document.getElementById("vpo-audio-file-info");
    if (audioInput && audioInfo) {
      audioInput.addEventListener("change", function () {
        const file = audioInput.files && audioInput.files[0];
        if (file) {
          audioInfo.textContent = file.name + " (" + formatBytes(file.size) + ")";
        } else {
          audioInfo.textContent = "";
        }
      });
    }
  }

  window.VPOUpload = {
    submit: submitUpload,
    init: bindForm,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindForm);
  } else {
    bindForm();
  }
  document.addEventListener("vpo:navigate", bindForm);
})();
