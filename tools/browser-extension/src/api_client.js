/**
 * Contrebombarde Next Import API client.
 *
 * Talks to `/api/v1/import/*` endpoints using a Personal Import Token (`cbimp_...`)
 * and handles direct binary uploads for audio and optional MIDI files.
 */

export class ApiError extends Error {
  constructor(message, { status = 0, data = null } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.data = data;
  }
}

/**
 * Gentle pacing helper with optional AbortSignal cancellation.
 */
export function sleep(ms, signal = null) {
  const duration = Math.max(0, Number(ms) || 0);
  if (duration === 0) return Promise.resolve();

  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }

    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    };

    const timer = setTimeout(() => {
      if (signal) signal.removeEventListener("abort", onAbort);
      resolve();
    }, duration);

    if (signal) {
      signal.addEventListener("abort", onAbort, { once: true });
    }
  });
}

export class ImportApiClient {
  /**
   * @param {object} options
   * @param {string} options.serverUrl Base URL of Contrebombarde Next (e.g. "http://127.0.0.1:8000")
   * @param {string} options.token Personal Import Token ("cbimp_...")
   * @param {typeof fetch} [options.fetchImpl] Optional fetch override for testing
   */
  constructor({ serverUrl, token, fetchImpl = null }) {
    if (!serverUrl) {
      throw new Error("serverUrl is required");
    }
    this.serverUrl = String(serverUrl).trim().replace(/\/+$/, "");
    this.token = String(token || "").trim();
    this._fetch = fetchImpl || globalThis.fetch.bind(globalThis);
  }

  /**
   * Instance convenience wrapper for gentle throttling.
   */
  sleep(ms, signal = null) {
    return sleep(ms, signal);
  }

  /**
   * Internal JSON request helper with Bearer authentication.
   */
  async _requestJson(path, { method = "GET", body = undefined, signal = null } = {}) {
    const url = `${this.serverUrl}${path}`;
    const headers = {
      Accept: "application/json",
    };
    if (this.token) {
      headers.Authorization = `Bearer ${this.token}`;
    }
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
    }

    const response = await this._fetch(url, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: signal || undefined,
    });

    const contentType = response.headers?.get?.("content-type") || "";
    let data = null;
    if (contentType.includes("application/json")) {
      try {
        data = await response.json();
      } catch {
        data = null;
      }
    } else {
      const text = await response.text().catch(() => "");
      data = text ? { detail: text } : null;
    }

    if (!response.ok) {
      const detail =
        data?.error ||
        data?.detail ||
        data?.message ||
        (typeof data === "string" ? data : null) ||
        `HTTP ${response.status} ${response.statusText}`;
      throw new ApiError(detail, { status: response.status, data });
    }

    return data;
  }

  /**
   * GET /api/v1/import/status/
   * Returns { ok, user: { username, remaining_quota_bytes }, max_upload_mb, existing_ids: [...] }
   */
  async checkStatus({ signal = null } = {}) {
    return this._requestJson("/api/v1/import/status/", {
      method: "GET",
      signal,
    });
  }

  /**
   * POST /api/v1/import/profile/
   */
  async importProfile(profilePayload, { signal = null } = {}) {
    const payload = {
      bio: profilePayload.bio || "",
      location: profilePayload.location || "",
      vpo_setup: profilePayload.vpo_setup || "",
      website_url: profilePayload.website_url || "",
      youtube_url: profilePayload.youtube_url || "",
      overwrite: Boolean(profilePayload.overwrite),
      create_missing_sample_sets:
        profilePayload.create_missing_sample_sets !== undefined
          ? Boolean(profilePayload.create_missing_sample_sets)
          : true,
      owned_sample_sets: Array.isArray(profilePayload.owned_sample_sets)
        ? profilePayload.owned_sample_sets.map((s) => ({
            name: s.name || "",
            producer: s.producer || "",
            organ_builder: s.organ_builder || "",
            location: s.location || "",
            official_url: s.official_url || "",
            acoustics: s.acoustics || "",
          }))
        : [],
    };

    return this._requestJson("/api/v1/import/profile/", {
      method: "POST",
      body: payload,
      signal,
    });
  }

  /**
   * POST /api/v1/import/recordings/init/
   * Returns { ok, already_exists, recording_id, audio_upload: { method, url, headers, object_key }, midi_upload }
   */
  async initRecording(recordingPayload, { signal = null } = {}) {
    const payload = {
      external_source: "contrebombarde_legacy",
      create_missing_sample_sets: true,
      allow_download: true,
      suppress_auto_forum_topic: true,
      ...recordingPayload,
    };

    return this._requestJson("/api/v1/import/recordings/init/", {
      method: "POST",
      body: payload,
      signal,
    });
  }

  /**
   * Direct binary upload to presigned storage or local upload URL.
   *
   * @param {{ method?: string, url: string, headers?: Record<string, string>, object_key?: string }} uploadSpec
   * @param {Blob|ArrayBuffer|Uint8Array} blob
   */
  async uploadBlob(uploadSpec, blob, { signal = null } = {}) {
    if (!uploadSpec || !uploadSpec.url) {
      throw new ApiError("Missing upload URL in upload specification", { status: 0 });
    }

    const targetUrl = /^https?:\/\//i.test(uploadSpec.url)
      ? uploadSpec.url
      : `${this.serverUrl}${uploadSpec.url.startsWith("/") ? "" : "/"}${uploadSpec.url}`;

    const method = (uploadSpec.method || "PUT").toUpperCase();
    const headers = { ...(uploadSpec.headers || {}) };

    const response = await this._fetch(targetUrl, {
      method,
      headers,
      body: blob,
      signal: signal || undefined,
    });

    if (!response.ok) {
      const errText = await response.text().catch(() => "");
      throw new ApiError(
        `Binary upload failed (${response.status} ${response.statusText})${errText ? `: ${errText.slice(0, 200)}` : ""}`,
        { status: response.status, data: errText }
      );
    }

    return {
      ok: true,
      status: response.status,
      object_key: uploadSpec.object_key || null,
    };
  }

  /**
   * POST /api/v1/import/recordings/{recording_id}/complete/
   */
  async completeRecording(
    recordingId,
    { audio_object_key, midi_object_key = null },
    { signal = null } = {}
  ) {
    if (!recordingId) {
      throw new ApiError("recordingId is required to complete upload", { status: 0 });
    }

    const encodedId = encodeURIComponent(String(recordingId));
    return this._requestJson(`/api/v1/import/recordings/${encodedId}/complete/`, {
      method: "POST",
      body: {
        audio_object_key,
        midi_object_key: midi_object_key || null,
      },
      signal,
    });
  }

  /**
   * POST /api/v1/import/playlists/
   * Returns { ok, playlist_id, created, title, linked_external_ids, missing_external_ids }
   */
  async importPlaylist(playlistPayload, { signal = null } = {}) {
    const payload = {
      external_source: playlistPayload.external_source || "contrebombarde_legacy",
      external_source_id: playlistPayload.external_source_id
        ? String(playlistPayload.external_source_id)
        : "",
      title: playlistPayload.title || "",
      description: playlistPayload.description || "",
      is_public:
        playlistPayload.is_public !== undefined
          ? Boolean(playlistPayload.is_public)
          : true,
      recording_external_ids: Array.isArray(playlistPayload.recording_external_ids)
        ? playlistPayload.recording_external_ids.map((id) => String(id)).filter(Boolean)
        : [],
    };

    return this._requestJson("/api/v1/import/playlists/", {
      method: "POST",
      body: payload,
      signal,
    });
  }
}

export default ImportApiClient;
