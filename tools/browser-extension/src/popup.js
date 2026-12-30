/**
 * Popup controller for Contrebombarde Migration Assistant (Manifest V3).
 */

import {
  DEFAULT_BASE_URL,
  normalizeLegacyDate,
  parseLoggedInUser,
  parsePlaylistDetail,
  parsePlaylistsList,
  parseProfileAndSampleSets,
  parseRecordingDetail,
  parseUploadsList,
} from "./parser.js";
import { ApiError, ImportApiClient, sleep } from "./api_client.js";

const LEGACY_HOME_URLS = [
  `${DEFAULT_BASE_URL}/concerthall/home`,
  `${DEFAULT_BASE_URL}/`,
];
const MAX_UPLOAD_PAGES = 100;
const SCAN_PAGE_DELAY_MS = 450;

const STORAGE_KEYS = {
  serverUrl: "cb_migrate_server_url",
  token: "cb_migrate_token",
  pacingDelay: "cb_migrate_pacing_delay",
};

const extApi = globalThis.browser || globalThis.chrome || null;

// --- Cross-browser WebExtension helpers ---

async function storageGet(keys) {
  if (!extApi?.storage?.local) return {};
  try {
    return await extApi.storage.local.get(keys);
  } catch {
    return new Promise((resolve) => {
      extApi.storage.local.get(keys, (items) => resolve(items || {}));
    });
  }
}

async function storageSet(items) {
  if (!extApi?.storage?.local) return;
  try {
    await extApi.storage.local.set(items);
  } catch {
    await new Promise((resolve) => extApi.storage.local.set(items, resolve));
  }
}

async function storageRemove(keys) {
  if (!extApi?.storage?.local) return;
  try {
    await extApi.storage.local.remove(keys);
  } catch {
    await new Promise((resolve) => extApi.storage.local.remove(keys, resolve));
  }
}

// Secret Personal Import Token storage:
// Prefer MV3 in-memory chrome.storage.session (cleared when the browser closes),
// falling back to popup-lifetime memory only. Never persist the token in storage.local.
let inMemoryToken = "";

async function tokenStorageGet() {
  const sessionArea = extApi?.storage?.session;
  if (!sessionArea) {
    return inMemoryToken;
  }
  try {
    const items = await sessionArea.get([STORAGE_KEYS.token]);
    const val = items?.[STORAGE_KEYS.token] || "";
    if (val) inMemoryToken = val;
    return val || inMemoryToken;
  } catch {
    return new Promise((resolve) => {
      try {
        sessionArea.get([STORAGE_KEYS.token], (items) => {
          const val = items?.[STORAGE_KEYS.token] || "";
          if (val) inMemoryToken = val;
          resolve(val || inMemoryToken);
        });
      } catch {
        resolve(inMemoryToken);
      }
    });
  }
}

async function tokenStorageSet(token) {
  inMemoryToken = String(token || "");
  // Proactively remove any legacy disk-persisted token from storage.local
  await storageRemove([STORAGE_KEYS.token]);

  const sessionArea = extApi?.storage?.session;
  if (!sessionArea) {
    return;
  }
  const payload = { [STORAGE_KEYS.token]: inMemoryToken };
  try {
    await sessionArea.set(payload);
  } catch {
    await new Promise((resolve) => {
      try {
        sessionArea.set(payload, resolve);
      } catch {
        resolve();
      }
    });
  }
}

async function tokenStorageClear() {
  inMemoryToken = "";
  await storageRemove([STORAGE_KEYS.token]);

  const sessionArea = extApi?.storage?.session;
  if (!sessionArea) {
    return;
  }
  try {
    await sessionArea.remove([STORAGE_KEYS.token]);
  } catch {
    await new Promise((resolve) => {
      try {
        sessionArea.remove([STORAGE_KEYS.token], resolve);
      } catch {
        resolve();
      }
    });
  }
}

// --- Security Guards ---

function validateTargetServerUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error(
      "Please enter a valid Target Server URL (e.g. https://concert.example.org or http://127.0.0.1:8000)."
    );
  }

  const protocol = parsed.protocol.toLowerCase();
  const hostname = parsed.hostname.toLowerCase();
  const isLocalDev = hostname === "localhost" || hostname === "127.0.0.1";

  if (protocol === "https:") {
    return `${parsed.origin}${parsed.pathname.replace(/\/+$/, "")}`;
  }
  if (protocol === "http:" && isLocalDev) {
    return `${parsed.origin}${parsed.pathname.replace(/\/+$/, "")}`;
  }
  if (protocol === "http:") {
    throw new Error(
      "Refusing insecure http:// Target Server URL for non-local host. Use https:// to protect your Personal Import Token in transit (http:// is allowed only for localhost or 127.0.0.1)."
    );
  }
  throw new Error(
    "Target Server URL must use https:// (or http:// for localhost / 127.0.0.1 only)."
  );
}

function assertLegacyHost(url) {
  let parsed;
  try {
    parsed = new URL(url, DEFAULT_BASE_URL);
  } catch {
    throw new Error(`Refusing credentialed request to invalid URL: ${url}`);
  }

  const protocol = parsed.protocol.toLowerCase();
  const hostname = parsed.hostname.toLowerCase();
  const isLegacyHost =
    hostname === "contrebombarde.com" || hostname.endsWith(".contrebombarde.com");

  if (protocol !== "https:" || !isLegacyHost) {
    throw new Error(
      `Blocked credentialed fetch to non-legacy origin: ${parsed.origin}`
    );
  }
  return parsed.toString();
}

async function ensureOriginPermission(urlString) {
  if (!extApi?.permissions) return true;
  let originPattern;
  try {
    const parsed = new URL(urlString);
    originPattern = `${parsed.origin}/*`;
  } catch {
    return false;
  }

  try {
    const alreadyGranted = await extApi.permissions.contains({
      origins: [originPattern],
    });
    if (alreadyGranted) return true;

    const granted = await extApi.permissions.request({
      origins: [originPattern],
    });
    return Boolean(granted);
  } catch {
    // Some browsers reject optional permission requests for already-declared host_permissions
    return true;
  }
}

// --- Formatting & MIME helpers ---

function formatBytes(bytes) {
  if (bytes === null || bytes === undefined || Number.isNaN(Number(bytes))) {
    return "Unknown";
  }
  const num = Number(bytes);
  if (num < 1024) return `${num} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = num / 1024;
  let idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  return `${value.toFixed(value >= 10 ? 1 : 2)} ${units[idx]}`;
}

function guessAudioContentType(filename, blobType) {
  if (blobType && blobType !== "application/octet-stream") {
    return blobType.split(";")[0].trim();
  }
  const lower = String(filename || "").toLowerCase();
  if (lower.endsWith(".mp3")) return "audio/mpeg";
  if (lower.endsWith(".flac")) return "audio/flac";
  if (lower.endsWith(".wav")) return "audio/wav";
  if (lower.endsWith(".ogg")) return "audio/ogg";
  if (lower.endsWith(".m4a")) return "audio/mp4";
  if (lower.endsWith(".aac")) return "audio/aac";
  return "application/octet-stream";
}

async function fetchHtmlDocument(url, { signal = null } = {}) {
  const safeUrl = assertLegacyHost(url);
  const response = await fetch(safeUrl, {
    method: "GET",
    credentials: "include",
    redirect: "follow",
    signal: signal || undefined,
  });

  if (response.url) {
    assertLegacyHost(response.url);
  }

  if (!response.ok) {
    throw new Error(`Legacy page returned HTTP ${response.status} for ${safeUrl}`);
  }

  const html = await response.text();
  const parser = new DOMParser();
  const doc = parser.parseFromString(html, "text/html");
  return {
    doc,
    finalUrl: response.url || safeUrl,
  };
}

// --- Application State ---

const state = {
  apiClient: null,
  serverStatus: null, // { ok, user: { username, remaining_quota_bytes }, max_upload_mb, existing_ids }
  existingIds: new Set(),
  legacyUser: null, // { loggedIn, username, userId, profileUrl }
  profileData: null, // { profile_username, bio, location, vpo_setup, website_url, youtube_url, owned_sample_sets, uploadsUrl, playlistsUrl, avatarUrl }
  uploads: [], // [{ external_source_id, title, url, composer_name, organ_name, organ_url, period_genre_name, dateText, original_published_at, selected, status }]
  playlists: [], // [{ external_source_id, title, url, pieceCount }]
  running: false,
  paused: false,
  stopRequested: false,
  abortController: null,
  pauseResolvers: [],
  logLines: [],
};

// --- DOM References ---

const els = {
  openTabBtn: document.getElementById("openTabBtn"),
  stepPill1: document.getElementById("stepPill1"),
  stepPill2: document.getElementById("stepPill2"),
  stepPill3: document.getElementById("stepPill3"),

  step1Section: document.getElementById("step1Section"),
  step2Section: document.getElementById("step2Section"),
  step3Section: document.getElementById("step3Section"),

  connectBadge: document.getElementById("connectBadge"),
  serverUrlInput: document.getElementById("serverUrlInput"),
  tokenInput: document.getElementById("tokenInput"),
  toggleTokenBtn: document.getElementById("toggleTokenBtn"),
  verifyBtn: document.getElementById("verifyBtn"),
  clearSavedBtn: document.getElementById("clearSavedBtn"),
  connectionResults: document.getElementById("connectionResults"),
  nextStatusText: document.getElementById("nextStatusText"),
  legacyStatusText: document.getElementById("legacyStatusText"),
  connectError: document.getElementById("connectError"),

  scanBadge: document.getElementById("scanBadge"),
  scanBtn: document.getElementById("scanBtn"),
  scanSpinner: document.getElementById("scanSpinner"),
  scanSummary: document.getElementById("scanSummary"),
  sumTotal: document.getElementById("sumTotal"),
  sumNew: document.getElementById("sumNew"),
  sumExisting: document.getElementById("sumExisting"),
  sumSampleSets: document.getElementById("sumSampleSets"),
  sumPlaylists: document.getElementById("sumPlaylists"),
  sampleSetPreviewWrap: document.getElementById("sampleSetPreviewWrap"),
  profilePreview: document.getElementById("profilePreview"),
  sampleSetPreviewList: document.getElementById("sampleSetPreviewList"),
  scanError: document.getElementById("scanError"),

  migrateBadge: document.getElementById("migrateBadge"),
  rightsConfirmedCheckbox: document.getElementById("rightsConfirmedCheckbox"),
  migrateProfileCheckbox: document.getElementById("migrateProfileCheckbox"),
  migrateProfileLabel: document.getElementById("migrateProfileLabel"),
  migratePlaylistsCheckbox: document.getElementById("migratePlaylistsCheckbox"),
  migratePlaylistsLabel: document.getElementById("migratePlaylistsLabel"),
  pacingDelayInput: document.getElementById("pacingDelayInput"),
  selectionCountLabel: document.getElementById("selectionCountLabel"),
  selectNewBtn: document.getElementById("selectNewBtn"),
  selectAllBtn: document.getElementById("selectAllBtn"),
  selectNoneBtn: document.getElementById("selectNoneBtn"),
  recordingsList: document.getElementById("recordingsList"),
  startBtn: document.getElementById("startBtn"),
  pauseBtn: document.getElementById("pauseBtn"),
  stopBtn: document.getElementById("stopBtn"),
  progressLabel: document.getElementById("progressLabel"),
  progressPercent: document.getElementById("progressPercent"),
  progressTrack: document.getElementById("progressTrack"),
  progressBar: document.getElementById("progressBar"),
  statusLog: document.getElementById("statusLog"),
  copyLogBtn: document.getElementById("copyLogBtn"),
  clearLogBtn: document.getElementById("clearLogBtn"),
};

// --- Logging & UI Helpers ---

function appendLog(message, level = "info") {
  const now = new Date();
  const timeStr = now.toTimeString().slice(0, 8);
  state.logLines.push(`[${timeStr}] [${level.toUpperCase()}] ${message}`);

  const entry = document.createElement("div");
  entry.className = `log-entry log-${level}`;

  const timeSpan = document.createElement("span");
  timeSpan.className = "log-time";
  timeSpan.textContent = `[${timeStr}]`;

  const msgSpan = document.createElement("span");
  msgSpan.textContent = message;

  entry.appendChild(timeSpan);
  entry.appendChild(msgSpan);
  els.statusLog.appendChild(entry);
  els.statusLog.scrollTop = els.statusLog.scrollHeight;
}

function setBadge(el, text, variant) {
  el.textContent = text;
  el.className = `badge badge-${variant}`;
}

function showAlert(el, message) {
  if (!message) {
    el.textContent = "";
    el.classList.add("hidden");
  } else {
    el.textContent = message;
    el.classList.remove("hidden");
  }
}

function updateStepper() {
  const connected = Boolean(state.serverStatus?.ok && state.legacyUser?.loggedIn);
  const scanned = Boolean(state.profileData !== null);

  els.stepPill1.className = `step-pill ${connected ? "done" : "active"}`;
  els.stepPill2.className = `step-pill ${scanned ? "done" : connected ? "active" : ""}`;
  els.stepPill3.className = `step-pill ${scanned ? "active" : ""}`;

  els.step2Section.classList.toggle("card-locked", !connected);
  els.scanBtn.disabled = !connected || state.running;

  els.step3Section.classList.toggle("card-locked", !scanned);
  updateStartButtonState();
}

function updateProgress(completed, total, label) {
  const pct = total > 0 ? Math.min(100, Math.round((completed / total) * 100)) : 0;
  els.progressLabel.textContent = label || `${completed} / ${total}`;
  els.progressPercent.textContent = `${pct}%`;
  els.progressBar.style.width = `${pct}%`;
  els.progressTrack.setAttribute("aria-valuenow", String(pct));
}

function updateSelectionSummary() {
  const selectedCount = state.uploads.filter((u) => u.selected).length;
  els.selectionCountLabel.textContent = `${selectedCount} of ${state.uploads.length} recordings selected`;
  updateStartButtonState();
}

function updateStartButtonState() {
  const scanned = state.profileData !== null;
  const rightsOk = els.rightsConfirmedCheckbox.checked;
  const wantsProfile = els.migrateProfileCheckbox.checked;
  const wantsPlaylists = els.migratePlaylistsCheckbox.checked && state.playlists.length > 0;
  const selectedRecordings = state.uploads.filter((u) => u.selected).length;
  const hasWork = wantsProfile || wantsPlaylists || selectedRecordings > 0;

  els.startBtn.disabled = !scanned || !rightsOk || !hasWork || state.running;
  els.pauseBtn.disabled = !state.running;
  els.stopBtn.disabled = !state.running;
}

function updateScanCounts() {
  const total = state.uploads.length;
  const existing = state.uploads.filter((u) => state.existingIds.has(u.external_source_id)).length;
  const fresh = total - existing;
  const setsCount = state.profileData?.owned_sample_sets?.length || 0;
  const playlistsCount = state.playlists.length;

  els.sumTotal.textContent = String(total);
  els.sumNew.textContent = String(fresh);
  els.sumExisting.textContent = String(existing);
  els.sumSampleSets.textContent = String(setsCount);
  if (els.sumPlaylists) {
    els.sumPlaylists.textContent = String(playlistsCount);
  }
}

function renderRecordingsList() {
  els.recordingsList.textContent = "";

  if (state.uploads.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "No uploaded recordings were found on your legacy account.";
    els.recordingsList.appendChild(empty);
    updateSelectionSummary();
    return;
  }

  for (const item of state.uploads) {
    const row = document.createElement("label");
    row.className = "recording-row";
    row.setAttribute("role", "listitem");

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = Boolean(item.selected);
    checkbox.disabled = state.running;
    checkbox.addEventListener("change", () => {
      item.selected = checkbox.checked;
      updateSelectionSummary();
    });

    const info = document.createElement("div");
    info.className = "recording-info";

    const title = document.createElement("div");
    title.className = "recording-title";
    title.textContent = item.title;
    title.title = item.title;

    const meta = document.createElement("div");
    meta.className = "recording-meta";
    const metaParts = [`ID #${item.external_source_id}`];
    if (item.composer_name) metaParts.push(item.composer_name);
    if (item.dateText) metaParts.push(item.dateText);
    meta.textContent = metaParts.join(" · ");

    info.appendChild(title);
    info.appendChild(meta);

    const statusBadge = document.createElement("span");
    const statusMap = {
      new: ["New", "burgundy"],
      imported: ["Imported", "success"],
      migrating: ["Migrating…", "gold"],
      done: ["Done", "success"],
      skipped: ["Skipped", "neutral"],
      error: ["Error", "error"],
    };
    const [badgeText, badgeVariant] = statusMap[item.status] || ["New", "neutral"];
    statusBadge.className = `badge badge-${badgeVariant}`;
    statusBadge.textContent = badgeText;

    row.appendChild(checkbox);
    row.appendChild(info);
    row.appendChild(statusBadge);
    els.recordingsList.appendChild(row);
  }

  updateSelectionSummary();
}

function renderProfilePreview() {
  const profile = state.profileData;
  if (!profile) {
    els.sampleSetPreviewWrap.classList.add("hidden");
    return;
  }

  const lines = [];
  if (profile.profile_username) lines.push(`User: ${profile.profile_username}`);
  if (profile.location) lines.push(`Location: ${profile.location}`);
  if (profile.vpo_setup) lines.push(`VPO Setup: ${profile.vpo_setup.replace(/\n/g, "; ").slice(0, 140)}`);
  if (profile.bio) lines.push(`Bio: ${profile.bio.slice(0, 120)}${profile.bio.length > 120 ? "…" : ""}`);
  if (profile.website_url) lines.push(`Website: ${profile.website_url}`);
  if (profile.youtube_url) lines.push(`YouTube: ${profile.youtube_url}`);

  els.profilePreview.textContent =
    lines.length > 0 ? lines.join(" | ") : "No profile text fields detected on legacy profile page.";

  els.sampleSetPreviewList.textContent = "";
  const sets = profile.owned_sample_sets || [];
  for (const s of sets) {
    const li = document.createElement("li");
    li.textContent = s.producer ? `${s.name} (${s.producer})` : s.name;
    els.sampleSetPreviewList.appendChild(li);
  }

  els.migrateProfileLabel.textContent =
    sets.length > 0
      ? `Migrate Profile & ${sets.length} Owned Sample Set${sets.length === 1 ? "" : "s"}`
      : "Migrate Profile & Owned Sample Sets";

  const plCount = state.playlists.length;
  els.migratePlaylistsLabel.textContent =
    plCount > 0
      ? `Migrate My Playlists (${plCount})`
      : "Migrate My Playlists (0 found)";
  els.migratePlaylistsCheckbox.checked = plCount > 0;

  els.sampleSetPreviewWrap.classList.remove("hidden");
}

// --- Step 1: Verify Connection ---

async function verifyLegacySession() {
  let lastError = null;
  for (const homeUrl of LEGACY_HOME_URLS) {
    try {
      const { doc, finalUrl } = await fetchHtmlDocument(homeUrl);
      const user = parseLoggedInUser(doc, finalUrl);
      if (user.loggedIn) {
        return user;
      }
      // If homepage responded OK but showed logged-out state, no need to retry unless error
      return user;
    } catch (err) {
      lastError = err;
    }
  }
  throw lastError || new Error("Could not reach contrebombarde.com");
}

async function handleVerifyConnection() {
  showAlert(els.connectError, "");
  const rawServerUrl = els.serverUrlInput.value.trim().replace(/\/+$/, "");
  const token = els.tokenInput.value.trim();

  let serverUrl;
  try {
    if (!rawServerUrl) {
      throw new Error(
        "Please enter a valid Target Server URL (e.g. https://concert.example.org or http://127.0.0.1:8000)."
      );
    }
    serverUrl = validateTargetServerUrl(rawServerUrl);
  } catch (urlErr) {
    showAlert(els.connectError, urlErr.message);
    return;
  }
  if (!token) {
    showAlert(els.connectError, "Please enter your Personal Import Token (cbimp_...).");
    return;
  }

  els.verifyBtn.disabled = true;
  setBadge(els.connectBadge, "Checking…", "gold");

  try {
    // Request optional host permission for custom production server URLs
    const hasPermission = await ensureOriginPermission(serverUrl);
    if (!hasPermission) {
      throw new Error(`Browser permission to access ${serverUrl} was declined.`);
    }

    // Persist non-secret server URL locally; keep secret token in session storage (or memory only)
    await storageSet({
      [STORAGE_KEYS.serverUrl]: serverUrl,
    });
    await tokenStorageSet(token);

    const client = new ImportApiClient({ serverUrl, token });
    els.connectionResults.classList.remove("hidden");
    els.nextStatusText.className = "status-value";
    els.nextStatusText.textContent = "Checking…";
    els.legacyStatusText.className = "status-value";
    els.legacyStatusText.textContent = "Checking…";

    const [nextResult, legacyResult] = await Promise.allSettled([
      client.checkStatus(),
      verifyLegacySession(),
    ]);

    let nextOk = false;
    let legacyOk = false;

    if (nextResult.status === "fulfilled" && nextResult.value?.ok) {
      const data = nextResult.value;
      state.apiClient = client;
      state.serverStatus = data;
      state.existingIds = new Set((data.existing_ids || []).map((id) => String(id)));

      const uname = data.user?.username || "Authenticated";
      const quota = formatBytes(data.user?.remaining_quota_bytes);
      const maxMb = data.max_upload_mb ? `${data.max_upload_mb} MB max` : "";
      els.nextStatusText.className = "status-value ok";
      els.nextStatusText.textContent = `${uname} · ${quota} free${maxMb ? ` (${maxMb})` : ""}`;
      nextOk = true;
      appendLog(
        `Connected to Contrebombarde Next as "${uname}" (${state.existingIds.size} already imported, ${quota} quota remaining).`,
        "success"
      );
    } else {
      state.serverStatus = null;
      const errMsg =
        nextResult.status === "rejected"
          ? nextResult.reason?.message || "Connection failed"
          : "Server returned ok=false";
      els.nextStatusText.className = "status-value err";
      els.nextStatusText.textContent = errMsg;
      appendLog(`Target server verification failed: ${errMsg}`, "error");
    }

    if (legacyResult.status === "fulfilled" && legacyResult.value?.loggedIn) {
      const lu = legacyResult.value;
      state.legacyUser = lu;
      const label = lu.username || (lu.userId ? `User #${lu.userId}` : "Signed in");
      els.legacyStatusText.className = "status-value ok";
      els.legacyStatusText.textContent = `Signed in as ${label}`;
      legacyOk = true;
      appendLog(
        `Verified legacy contrebombarde.com login: ${label}${lu.userId ? ` (ID ${lu.userId})` : ""}.`,
        "success"
      );
    } else if (legacyResult.status === "fulfilled") {
      state.legacyUser = { loggedIn: false, username: null, userId: null, profileUrl: null };
      els.legacyStatusText.className = "status-value err";
      els.legacyStatusText.textContent = "";
      const msg = document.createTextNode("Not signed in — ");
      const loginLink = document.createElement("a");
      loginLink.href = DEFAULT_BASE_URL;
      loginLink.target = "_blank";
      loginLink.rel = "noopener noreferrer";
      loginLink.textContent = "Sign in at contrebombarde.com";
      els.legacyStatusText.appendChild(msg);
      els.legacyStatusText.appendChild(loginLink);
      appendLog("Legacy contrebombarde.com session not logged in. Please sign in first.", "warn");
    } else {
      state.legacyUser = null;
      const errMsg = legacyResult.reason?.message || "Failed to reach contrebombarde.com";
      els.legacyStatusText.className = "status-value err";
      els.legacyStatusText.textContent = errMsg;
      appendLog(`Legacy site check failed: ${errMsg}`, "error");
    }

    if (nextOk && legacyOk) {
      setBadge(els.connectBadge, "Connected", "success");
    } else {
      setBadge(els.connectBadge, "Action needed", "warn");
    }
  } catch (err) {
    setBadge(els.connectBadge, "Error", "error");
    showAlert(els.connectError, err.message || "Verification failed.");
    appendLog(`Connection check error: ${err.message}`, "error");
  } finally {
    els.verifyBtn.disabled = false;
    updateStepper();
  }
}

// --- Step 2: Scan My Contrebombarde Account ---

async function handleScanAccount() {
  showAlert(els.scanError, "");

  if (!state.legacyUser?.loggedIn) {
    showAlert(els.scanError, "Verify your contrebombarde.com login in Step 1 first.");
    return;
  }

  els.scanBtn.disabled = true;
  els.scanSpinner.classList.remove("hidden");
  setBadge(els.scanBadge, "Scanning…", "gold");

  try {
    // 1. Fetch the logged-in user's own profile page
    const profileUrl =
      state.legacyUser.profileUrl ||
      (state.legacyUser.userId
        ? `${DEFAULT_BASE_URL}/concerthall/user/${state.legacyUser.userId}`
        : `${DEFAULT_BASE_URL}/concerthall/myprofile`);

    appendLog(`Scanning your legacy profile: ${profileUrl}`);
    const { doc: profileDoc, finalUrl: resolvedProfileUrl } = await fetchHtmlDocument(profileUrl);

    // Double-check the fetched page is still authenticated
    const sessionCheck = parseLoggedInUser(profileDoc, resolvedProfileUrl);
    if (!sessionCheck.loggedIn) {
      throw new Error("Legacy session expired while loading your profile. Please sign in again.");
    }

    const parsedProfile = parseProfileAndSampleSets(profileDoc, resolvedProfileUrl);
    state.profileData = parsedProfile;

    appendLog(
      `Found ${parsedProfile.owned_sample_sets.length} owned sample set(s) on your profile.`,
      "info"
    );

    // 2. Scan uploads (check profile page first, then paginate uploadsUrl if distinct)
    const collectedById = new Map();
    const visitedUrls = new Set();

    const addParsedItems = (items) => {
      for (const item of items) {
        if (!collectedById.has(item.external_source_id)) {
          const isImported = state.existingIds.has(item.external_source_id);
          collectedById.set(item.external_source_id, {
            ...item,
            selected: !isImported,
            status: isImported ? "imported" : "new",
          });
        }
      }
    };

    let nextUrl = parsedProfile.uploadsUrl;
    if (!nextUrl && state.legacyUser.userId) {
      nextUrl = `${DEFAULT_BASE_URL}/concerthall/user/${state.legacyUser.userId}/uploads`;
    }

    // Also parse any recording links listed directly on the profile page itself
    const profileUploads = parseUploadsList(profileDoc, resolvedProfileUrl);
    addParsedItems(profileUploads.items);
    if (profileUploads.viewAllUrl) {
      nextUrl = profileUploads.viewAllUrl;
    } else if (!nextUrl && profileUploads.nextPageUrl) {
      nextUrl = profileUploads.nextPageUrl;
    }

    visitedUrls.add(resolvedProfileUrl);

    let pageCount = 0;
    while (nextUrl && !visitedUrls.has(nextUrl) && pageCount < MAX_UPLOAD_PAGES) {
      visitedUrls.add(nextUrl);
      pageCount += 1;
      els.scanSpinner.textContent = `Scanning uploads page ${pageCount}…`;

      try {
        const { doc: listDoc, finalUrl: listFinalUrl } = await fetchHtmlDocument(nextUrl);
        visitedUrls.add(listFinalUrl);

        const parsedList = parseUploadsList(listDoc, listFinalUrl);

        // Automatically follow `View All` (`/uploads/view_all`) so all uploads are discovered in one fetch
        if (parsedList.viewAllUrl && !visitedUrls.has(parsedList.viewAllUrl)) {
          appendLog(`Found "View All" link; fetching full uploads list…`);
          els.scanSpinner.textContent = "Scanning all uploads…";
          await sleep(SCAN_PAGE_DELAY_MS);
          visitedUrls.add(parsedList.viewAllUrl);
          try {
            const safeViewAllUrl = assertLegacyHost(parsedList.viewAllUrl);
            const { doc: allDoc, finalUrl: allFinalUrl } = await fetchHtmlDocument(safeViewAllUrl);
            visitedUrls.add(allFinalUrl);
            const parsedAll = parseUploadsList(allDoc, allFinalUrl);
            addParsedItems(parsedAll.items);
            appendLog(`All Uploads page: found ${parsedAll.items.length} recording(s).`);
            nextUrl = parsedAll.nextPageUrl;
          } catch (viewAllErr) {
            appendLog(
              `Could not load View All uploads page (${viewAllErr.message}); using uploads page results.`,
              "warn"
            );
            addParsedItems(parsedList.items);
            nextUrl = parsedList.nextPageUrl;
          }
        } else {
          addParsedItems(parsedList.items);
          appendLog(`Uploads page ${pageCount}: found ${parsedList.items.length} recording(s).`);
          nextUrl = parsedList.nextPageUrl;
        }

        if (nextUrl && !visitedUrls.has(nextUrl)) {
          await sleep(SCAN_PAGE_DELAY_MS);
        }
      } catch (pageErr) {
        // If fallback uploads URL 404s when profile already had uploads, warn gently
        if (pageCount === 1 && collectedById.size > 0) {
          appendLog(`Note: could not load separate uploads page (${pageErr.message}); using recordings found on profile.`, "warn");
          break;
        }
        throw pageErr;
      }
    }

    state.uploads = Array.from(collectedById.values());

    // 3. Scan user's playlists list (`playlistsUrl`)
    state.playlists = [];
    const playlistsUrl =
      parsedProfile.playlistsUrl ||
      (state.legacyUser.userId
        ? `${DEFAULT_BASE_URL}/concerthall/user/${state.legacyUser.userId}/playlists`
        : null);
    if (playlistsUrl) {
      els.scanSpinner.textContent = "Scanning playlists…";
      try {
        await sleep(SCAN_PAGE_DELAY_MS);
        const safePlaylistsUrl = assertLegacyHost(playlistsUrl);
        const { doc: plDoc, finalUrl: plFinalUrl } = await fetchHtmlDocument(safePlaylistsUrl);
        const parsedPlaylists = parsePlaylistsList(plDoc, plFinalUrl);
        state.playlists = parsedPlaylists.playlists;
        appendLog(`Found ${state.playlists.length} playlist(s) on your legacy account.`, "info");
      } catch (plErr) {
        appendLog(`Note: could not scan playlists (${plErr.message}).`, "warn");
      }
    }

    els.scanSummary.classList.remove("hidden");
    updateScanCounts();
    renderProfilePreview();
    renderRecordingsList();

    const newCount = state.uploads.filter((u) => !state.existingIds.has(u.external_source_id)).length;
    setBadge(els.scanBadge, `${newCount} new`, "success");
    appendLog(
      `Scan complete: ${state.uploads.length} total upload(s) (${newCount} new, ${state.uploads.length - newCount} already imported) and ${state.playlists.length} playlist(s).`,
      "success"
    );
  } catch (err) {
    setBadge(els.scanBadge, "Scan failed", "error");
    showAlert(els.scanError, err.message || "Failed to scan legacy account.");
    appendLog(`Scan error: ${err.message}`, "error");
  } finally {
    els.scanSpinner.classList.add("hidden");
    els.scanSpinner.textContent = "Scanning pages…";
    els.scanBtn.disabled = false;
    updateStepper();
  }
}

// --- Step 3: Migration Engine ---

async function waitIfPaused(signal) {
  while (state.paused && !state.stopRequested) {
    if (signal?.aborted) {
      throw new DOMException("Aborted", "AbortError");
    }
    await new Promise((resolve) => {
      state.pauseResolvers.push(resolve);
    });
  }
  if (state.stopRequested || signal?.aborted) {
    throw new DOMException("Aborted", "AbortError");
  }
}

function wakePausedWaiters() {
  const waiters = state.pauseResolvers.splice(0, state.pauseResolvers.length);
  for (const resolve of waiters) resolve();
}

async function migrateSingleRecording(item, signal) {
  const extId = item.external_source_id;

  // 1. Fetch and parse legacy detail page
  appendLog(`Fetching metadata for "${item.title}" (#${extId})…`);
  const { doc, finalUrl } = await fetchHtmlDocument(item.url, { signal });
  const pageUser = parseLoggedInUser(doc, finalUrl);
  const detail = parseRecordingDetail(doc, finalUrl, extId);

  // Enforce ownership when both uploader_user_id and logged_user_id are present
  const loggedUserId = pageUser.userId || state.legacyUser?.userId || null;
  if (
    detail.uploader_user_id &&
    loggedUserId &&
    String(detail.uploader_user_id) !== String(loggedUserId)
  ) {
    const ownerLabel = detail.uploader_username
      ? `${detail.uploader_username} (#${detail.uploader_user_id})`
      : `user #${detail.uploader_user_id}`;
    throw new Error(
      `Ownership mismatch: recording #${extId} belongs to ${ownerLabel}, not your logged-in account (#${loggedUserId}).`
    );
  }

  if (!detail.audio_url) {
    throw new Error("No downloadable audio URL found on legacy recording page.");
  }

  // 2. Download audio binary with legacy session cookies (strictly legacy host only)
  const safeAudioUrl = assertLegacyHost(detail.audio_url);
  appendLog(`Downloading audio: ${detail.audio_filename || safeAudioUrl}`);
  const audioResp = await fetch(safeAudioUrl, {
    method: "GET",
    credentials: "include",
    signal,
  });
  if (audioResp.url) {
    assertLegacyHost(audioResp.url);
  }
  if (!audioResp.ok) {
    throw new Error(`Audio download failed (HTTP ${audioResp.status}).`);
  }
  const audioBlob = await audioResp.blob();
  if (!audioBlob || audioBlob.size === 0) {
    throw new Error("Downloaded audio file was empty (0 bytes).");
  }

  const maxBytes = state.serverStatus?.max_upload_mb
    ? Number(state.serverStatus.max_upload_mb) * 1024 * 1024
    : null;
  if (maxBytes && audioBlob.size > maxBytes) {
    throw new Error(
      `Audio file (${formatBytes(audioBlob.size)}) exceeds server limit (${state.serverStatus.max_upload_mb} MB).`
    );
  }

  const audioFilename = detail.audio_filename || `cb_${extId}.mp3`;
  const audioContentType = guessAudioContentType(audioFilename, audioBlob.type);

  // 3. Download optional MIDI file (strictly legacy host only)
  let midiBlob = null;
  let midiFilename = null;
  if (detail.midi_url) {
    try {
      const safeMidiUrl = assertLegacyHost(detail.midi_url);
      appendLog(`Downloading MIDI: ${detail.midi_filename || safeMidiUrl}`);
      const midiResp = await fetch(safeMidiUrl, {
        method: "GET",
        credentials: "include",
        signal,
      });
      if (midiResp.url) {
        assertLegacyHost(midiResp.url);
      }
      if (midiResp.ok) {
        const candidate = await midiResp.blob();
        if (candidate && candidate.size > 0) {
          midiBlob = candidate;
          midiFilename = detail.midi_filename || `cb_${extId}.mid`;
        }
      } else {
        appendLog(`MIDI download returned HTTP ${midiResp.status}; continuing with audio only.`, "warn");
      }
    } catch (midiErr) {
      if (midiErr.name === "AbortError") throw midiErr;
      appendLog(`MIDI download skipped (${midiErr.message}); continuing with audio only.`, "warn");
    }
  }

  // 4. Init recording import on Contrebombarde Next
  const initPayload = {
    external_source: "contrebombarde_legacy",
    external_source_id: String(detail.external_source_id || extId),
    title: detail.title || item.title || `Recording ${extId}`,
    rights_confirmed: true,
    composer_name: detail.composer_name || item.composer_name || "",
    catalogue_number: detail.catalogue_number || "",
    period_genre_name: detail.period_genre_name || item.period_genre_name || "",
    sample_sets:
      detail.sample_sets && detail.sample_sets.length > 0
        ? detail.sample_sets
        : item.organ_name
          ? [{ name: item.organ_name, producer: "", official_url: item.organ_url || "" }]
          : [],
    create_missing_sample_sets: true,
    vpo_software_name: detail.vpo_software_name || "",
    vpo_software_version: detail.vpo_software_version || "",
    acoustics: detail.acoustics || "",
    is_live_performance: Boolean(detail.is_live_performance),
    registration_notes: detail.registration_notes || "",
    description: detail.description || "",
    tags: detail.tags || [],
    score_url: detail.score_url || "",
    youtube_url: detail.youtube_url || "",
    allow_download: true,
    original_published_at:
      detail.original_published_at ||
      item.original_published_at ||
      normalizeLegacyDate(item.dateText) ||
      null,
    suppress_auto_forum_topic: true,
    audio_filename: audioFilename,
    audio_size_bytes: audioBlob.size,
    audio_content_type: audioContentType,
    midi_filename: midiFilename,
    midi_size_bytes: midiBlob ? midiBlob.size : null,
  };

  const initRes = await state.apiClient.initRecording(initPayload, { signal });
  if (initRes.already_exists) {
    state.existingIds.add(extId);
    return { status: "imported" };
  }

  if (!initRes.recording_id || !initRes.audio_upload?.url) {
    throw new Error("Server init response missing recording_id or audio_upload URL.");
  }

  // 5. Direct binary upload for audio (and optional MIDI)
  appendLog(`Uploading audio (${formatBytes(audioBlob.size)}) to Contrebombarde Next…`);
  await state.apiClient.uploadBlob(initRes.audio_upload, audioBlob, { signal });

  let midiObjectKey = null;
  if (midiBlob && initRes.midi_upload?.url) {
    appendLog(`Uploading MIDI (${formatBytes(midiBlob.size)})…`);
    await state.apiClient.uploadBlob(initRes.midi_upload, midiBlob, { signal });
    midiObjectKey = initRes.midi_upload.object_key || null;
  }

  // 6. Finalize recording import
  await state.apiClient.completeRecording(
    initRes.recording_id,
    {
      audio_object_key: initRes.audio_upload.object_key,
      midi_object_key: midiObjectKey,
    },
    { signal }
  );

  state.existingIds.add(extId);
  return { status: "done", recordingId: initRes.recording_id };
}

async function handleStartMigration() {
  if (!state.apiClient || !state.profileData) return;
  if (!els.rightsConfirmedCheckbox.checked) return;

  const pacingSeconds = Math.max(0.5, Number(els.pacingDelayInput.value) || 2.5);
  await storageSet({ [STORAGE_KEYS.pacingDelay]: pacingSeconds });

  const wantsProfile = els.migrateProfileCheckbox.checked;
  const selectedItems = state.uploads.filter((u) => u.selected);
  const playlistsToMigrate =
    els.migratePlaylistsCheckbox.checked && state.playlists.length > 0
      ? [...state.playlists]
      : [];
  const totalSteps = (wantsProfile ? 1 : 0) + selectedItems.length + playlistsToMigrate.length;
  if (totalSteps === 0) return;

  state.running = true;
  state.paused = false;
  state.stopRequested = false;
  state.abortController = new AbortController();
  const { signal } = state.abortController;

  els.pauseBtn.textContent = "Pause";
  setBadge(els.migrateBadge, "Running", "gold");
  updateStepper();
  renderRecordingsList();

  let completedSteps = 0;
  let succeededCount = 0;
  let skippedCount = 0;
  let errorCount = 0;

  updateProgress(0, totalSteps, `Starting migration (0 / ${totalSteps})…`);
  appendLog(
    `Migration started: ${wantsProfile ? "profile + " : ""}${selectedItems.length} recording(s)${playlistsToMigrate.length > 0 ? ` + ${playlistsToMigrate.length} playlist(s)` : ""}, pacing ${pacingSeconds}s.`
  );

  try {
    // Step A: Migrate profile & owned sample sets
    if (wantsProfile) {
      await waitIfPaused(signal);
      updateProgress(completedSteps, totalSteps, "Migrating profile & owned sample sets…");
      appendLog("Importing profile & owned sample sets…");

      try {
        await state.apiClient.importProfile(
          {
            bio: state.profileData.bio,
            location: state.profileData.location,
            vpo_setup: state.profileData.vpo_setup,
            website_url: state.profileData.website_url,
            youtube_url: state.profileData.youtube_url,
            overwrite: false,
            create_missing_sample_sets: true,
            owned_sample_sets: state.profileData.owned_sample_sets || [],
          },
          { signal }
        );
        succeededCount += 1;
        appendLog(
          `Profile & ${(state.profileData.owned_sample_sets || []).length} owned sample set(s) imported.`,
          "success"
        );
      } catch (profileErr) {
        if (profileErr.name === "AbortError") throw profileErr;
        errorCount += 1;
        appendLog(`Profile import error: ${profileErr.message}`, "error");
      }

      completedSteps += 1;
      updateProgress(completedSteps, totalSteps, `Completed ${completedSteps} / ${totalSteps}`);
    }

    // Step B: Migrate each selected recording
    for (let i = 0; i < selectedItems.length; i += 1) {
      const item = selectedItems[i];
      await waitIfPaused(signal);

      item.status = "migrating";
      renderRecordingsList();
      updateProgress(
        completedSteps,
        totalSteps,
        `[${i + 1}/${selectedItems.length}] ${item.title}`
      );

      try {
        const outcome = await migrateSingleRecording(item, signal);
        if (outcome.status === "imported") {
          item.status = "imported";
          item.selected = false;
          skippedCount += 1;
          appendLog(`Already imported on server: "${item.title}" (#${item.external_source_id}).`, "warn");
        } else {
          item.status = "done";
          item.selected = false;
          succeededCount += 1;
          appendLog(`Migrated "${item.title}" (#${item.external_source_id}) successfully.`, "success");
        }
      } catch (recErr) {
        if (recErr.name === "AbortError" || state.stopRequested) {
          item.status = state.existingIds.has(item.external_source_id) ? "imported" : "new";
          throw recErr;
        }
        item.status = "error";
        errorCount += 1;
        const detail =
          recErr instanceof ApiError && recErr.status
            ? `[HTTP ${recErr.status}] ${recErr.message}`
            : recErr.message;
        appendLog(`Failed "${item.title}" (#${item.external_source_id}): ${detail}`, "error");
      }

      completedSteps += 1;
      updateScanCounts();
      renderRecordingsList();
      updateProgress(completedSteps, totalSteps, `Completed ${completedSteps} / ${totalSteps}`);

      // Polite pacing delay between recordings (or before playlists)
      if ((i < selectedItems.length - 1 || playlistsToMigrate.length > 0) && !state.stopRequested) {
        await waitIfPaused(signal);
        updateProgress(
          completedSteps,
          totalSteps,
          i < selectedItems.length - 1
            ? `Pacing ${pacingSeconds}s before next recording…`
            : `Pacing ${pacingSeconds}s before migrating playlists…`
        );
        await sleep(pacingSeconds * 1000, signal);
      }
    }

    // Step C: Migrate user's playlists (after recordings so tracks link cleanly)
    for (let i = 0; i < playlistsToMigrate.length; i += 1) {
      const pl = playlistsToMigrate[i];
      await waitIfPaused(signal);

      updateProgress(
        completedSteps,
        totalSteps,
        `Playlist [${i + 1}/${playlistsToMigrate.length}] ${pl.title}`
      );

      try {
        appendLog(`Fetching playlist "${pl.title}" (#${pl.external_source_id})…`);
        const safePlaylistUrl = assertLegacyHost(pl.url);
        const { doc: plDoc, finalUrl: plFinalUrl } = await fetchHtmlDocument(safePlaylistUrl, { signal });
        const detail = parsePlaylistDetail(plDoc, plFinalUrl, pl.external_source_id);

        const recordingExternalIds = detail.tracks
          .map((t) => t.external_source_id)
          .filter(Boolean);

        const plRes = await state.apiClient.importPlaylist(
          {
            external_source: "contrebombarde_legacy",
            external_source_id: detail.external_source_id || pl.external_source_id,
            title: detail.title || pl.title,
            description: "",
            is_public: true,
            recording_external_ids: recordingExternalIds,
          },
          { signal }
        );

        succeededCount += 1;
        const linked = Array.isArray(plRes?.linked_external_ids)
          ? plRes.linked_external_ids.length
          : 0;
        const missing = Array.isArray(plRes?.missing_external_ids)
          ? plRes.missing_external_ids.length
          : 0;
        appendLog(
          `Migrated playlist "${detail.title || pl.title}" (#${pl.external_source_id}): ${linked}/${recordingExternalIds.length} track(s) linked${missing > 0 ? ` (${missing} not yet imported)` : ""}.`,
          "success"
        );
      } catch (plErr) {
        if (plErr.name === "AbortError" || state.stopRequested) {
          throw plErr;
        }
        errorCount += 1;
        const detailMsg =
          plErr instanceof ApiError && plErr.status
            ? `[HTTP ${plErr.status}] ${plErr.message}`
            : plErr.message;
        appendLog(
          `Failed playlist "${pl.title}" (#${pl.external_source_id}): ${detailMsg}`,
          "error"
        );
      }

      completedSteps += 1;
      updateProgress(completedSteps, totalSteps, `Completed ${completedSteps} / ${totalSteps}`);

      // Polite pacing delay between playlists
      if (i < playlistsToMigrate.length - 1 && !state.stopRequested) {
        await waitIfPaused(signal);
        updateProgress(
          completedSteps,
          totalSteps,
          `Pacing ${pacingSeconds}s before next playlist…`
        );
        await sleep(pacingSeconds * 1000, signal);
      }
    }

    setBadge(els.migrateBadge, errorCount > 0 ? "Finished with errors" : "Complete", errorCount > 0 ? "warn" : "success");
    updateProgress(
      completedSteps,
      totalSteps,
      `Done — ${succeededCount} imported, ${skippedCount} already existed, ${errorCount} failed`
    );
    appendLog(
      `Migration finished: ${succeededCount} imported, ${skippedCount} skipped, ${errorCount} failed.`,
      errorCount > 0 ? "warn" : "success"
    );
  } catch (err) {
    if (err.name === "AbortError" || state.stopRequested) {
      setBadge(els.migrateBadge, "Stopped", "warn");
      updateProgress(completedSteps, totalSteps, `Stopped at ${completedSteps} / ${totalSteps}`);
      appendLog(
        `Migration stopped by user (${succeededCount} imported, ${skippedCount} skipped, ${errorCount} failed).`,
        "warn"
      );
    } else {
      setBadge(els.migrateBadge, "Error", "error");
      appendLog(`Unexpected migration error: ${err.message}`, "error");
    }
  } finally {
    state.running = false;
    state.paused = false;
    state.stopRequested = false;
    state.abortController = null;
    wakePausedWaiters();
    els.pauseBtn.textContent = "Pause";
    renderRecordingsList();
    updateStepper();
  }
}

function handlePauseToggle() {
  if (!state.running) return;
  state.paused = !state.paused;
  if (state.paused) {
    els.pauseBtn.textContent = "Resume";
    setBadge(els.migrateBadge, "Paused", "warn");
    appendLog("Migration paused. Click Resume to continue.", "warn");
  } else {
    els.pauseBtn.textContent = "Pause";
    setBadge(els.migrateBadge, "Running", "gold");
    appendLog("Migration resumed.", "info");
    wakePausedWaiters();
  }
}

function handleStopMigration() {
  if (!state.running) return;
  state.stopRequested = true;
  state.paused = false;
  wakePausedWaiters();
  if (state.abortController) {
    state.abortController.abort();
  }
}

// --- Event Wiring & Initialization ---

async function init() {
  const saved = await storageGet([
    STORAGE_KEYS.serverUrl,
    STORAGE_KEYS.pacingDelay,
  ]);
  // Scrub any legacy token previously written to disk-backed storage.local
  await storageRemove([STORAGE_KEYS.token]);
  const savedToken = await tokenStorageGet();

  if (saved[STORAGE_KEYS.serverUrl]) {
    els.serverUrlInput.value = saved[STORAGE_KEYS.serverUrl];
  }
  if (savedToken) {
    els.tokenInput.value = savedToken;
  }
  if (saved[STORAGE_KEYS.pacingDelay]) {
    els.pacingDelayInput.value = String(saved[STORAGE_KEYS.pacingDelay]);
  }

  els.openTabBtn.addEventListener("click", () => {
    if (extApi?.runtime?.getURL) {
      const url = extApi.runtime.getURL("popup.html");
      if (extApi.tabs?.create) {
        extApi.tabs.create({ url });
      } else {
        window.open(url, "_blank", "noopener,noreferrer");
      }
    }
  });

  els.toggleTokenBtn.addEventListener("click", () => {
    const isPassword = els.tokenInput.type === "password";
    els.tokenInput.type = isPassword ? "text" : "password";
    els.toggleTokenBtn.textContent = isPassword ? "Hide" : "Show";
  });

  els.clearSavedBtn.addEventListener("click", async () => {
    await storageRemove([STORAGE_KEYS.serverUrl, STORAGE_KEYS.token, STORAGE_KEYS.pacingDelay]);
    await tokenStorageClear();
    els.serverUrlInput.value = "http://127.0.0.1:8000";
    els.tokenInput.value = "";
    els.pacingDelayInput.value = "2.5";
    appendLog("Cleared saved server URL and session import token from browser storage.");
  });

  els.verifyBtn.addEventListener("click", handleVerifyConnection);
  els.scanBtn.addEventListener("click", handleScanAccount);

  els.rightsConfirmedCheckbox.addEventListener("change", updateStartButtonState);
  els.migrateProfileCheckbox.addEventListener("change", updateStartButtonState);
  els.migratePlaylistsCheckbox.addEventListener("change", updateStartButtonState);

  els.selectNewBtn.addEventListener("click", () => {
    if (state.running) return;
    for (const item of state.uploads) {
      item.selected = !state.existingIds.has(item.external_source_id);
    }
    renderRecordingsList();
  });

  els.selectAllBtn.addEventListener("click", () => {
    if (state.running) return;
    for (const item of state.uploads) {
      item.selected = true;
    }
    renderRecordingsList();
  });

  els.selectNoneBtn.addEventListener("click", () => {
    if (state.running) return;
    for (const item of state.uploads) {
      item.selected = false;
    }
    renderRecordingsList();
  });

  els.startBtn.addEventListener("click", handleStartMigration);
  els.pauseBtn.addEventListener("click", handlePauseToggle);
  els.stopBtn.addEventListener("click", handleStopMigration);

  els.clearLogBtn.addEventListener("click", () => {
    state.logLines = [];
    els.statusLog.textContent = "";
  });

  els.copyLogBtn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(state.logLines.join("\n"));
      appendLog("Copied log to clipboard.");
    } catch {
      appendLog("Unable to copy log automatically.", "warn");
    }
  });

  appendLog("Ready. Enter your Target Server URL and Personal Import Token to begin.");
  updateStepper();
}

init();
