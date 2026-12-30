# Contrebombarde Migration Assistant (Browser Extension)

A Manifest V3 browser extension for migrating **your own** recordings, metadata, profile details, and owned sample sets from legacy `contrebombarde.com` into **Contrebombarde Next**.

## Safety & Ownership Principles

- **Own account only**: Step 1 strictly verifies your active login session on `contrebombarde.com` and detects your own user ID/profile URL before scanning.
- **Explicit rights confirmation**: Migration cannot start until you explicitly confirm that you hold performance rights to the selected recordings (`rights_confirmed: true`).
- **Idempotent & resumable**: Checks `existing_ids` on the target server so already-imported recordings are skipped cleanly, and supports configurable request pacing (default `2.5s`), Pause/Resume, and Stop.
- **Pop-out tab mode**: Click **Pop out ↗** in the header to run long migrations in a full browser tab without accidentally closing the extension popup.

## Security Hardening & Packaging Notes

- **HTTPS enforcement**: `src/popup.js` refuses plaintext `http://` Target Server URLs for any non-local host so your Bearer Personal Import Token is never sent unencrypted over the network (`http://` is permitted **only** for `localhost` and `127.0.0.1`). `manifest.json` restricts `optional_host_permissions` strictly to `https://*/*`.
- **Session-only token storage**: The Personal Import Token is stored in MV3 `chrome.storage.session` (in-memory only, cleared automatically when the browser closes), with an in-memory-only fallback if `storage.session` is unavailable. The raw token is **never** persisted to disk in `storage.local` (and any legacy entry in `storage.local` is scrubbed on startup).
- **Strict `contrebombarde.com` credentialed-fetch guard**: Before every cookie-authenticated `fetch(..., { credentials: "include" })` — including HTML page scans, "View All" upload listings, playlists, audio downloads, and MIDI downloads — `assertLegacyHost(url)` verifies that the URL uses `https://` and targets `contrebombarde.com` or `*.contrebombarde.com` (and re-verifies the final URL after redirects).
- **`[LOCAL/DEV ONLY]` host permissions in `manifest.json`**: `manifest.json` currently includes `http://127.0.0.1:8000/*` and `http://localhost:8000/*` in `host_permissions` for local development convenience. **Remove those two localhost entries before packaging or submitting to the Chrome Web Store or Firefox Add-ons (AMO).**

---

## Installation

### Chrome, Edge, and Brave

1. Open the extensions management page:
   - Chrome: `chrome://extensions`
   - Edge: `edge://extensions`
   - Brave: `brave://extensions`
2. Enable **Developer mode** (toggle in the top-right corner).
3. Click **Load unpacked**.
4. Select this directory: `tools/browser-extension/`.
5. Pin **Contrebombarde Migration Assistant** to your toolbar and click it to open.

### Firefox

1. Open `about:debugging#/runtime/this-firefox`.
2. Click **Load Temporary Add-on…**.
3. Select `tools/browser-extension/manifest.json`.
4. Click the extension icon in your toolbar (or the Extensions puzzle menu) to open.

---

## Usage

1. **Sign in to legacy `contrebombarde.com`** in the same browser profile.
2. Generate a **Personal Import Token** (`cbimp_...`) in your Contrebombarde Next account settings.
3. Open the extension popup:
   - **Step 1 — Connect**: Enter your Target Server URL (default `http://127.0.0.1:8000`) and Personal Import Token, then click **Verify Connection**. If using a custom production domain, approve the browser's optional host permission prompt.
   - **Step 2 — Scan**: Click **Scan My Account** to inspect your profile, owned sample sets, and paginated uploads list. Already-imported items are automatically marked.
   - **Step 3 — Migrate**: Check the **Rights Confirmation** box, choose whether to import your profile/owned sample sets and which recordings to migrate, adjust the pacing delay if desired, and click **Start Migration**.

---

## Adjusting Legacy HTML Selectors

All CSS selectors used to parse legacy `contrebombarde.com` HTML pages are centralized at the top of `src/parser.js` inside the exported `SELECTORS` object:

- `SELECTORS.auth`: Logout indicators, authenticated profile links, and username elements used by `parseLoggedInUser(doc)`.
- `SELECTORS.profile`: Bio, location, VPO setup, external links, owned sample sets, and uploads link used by `parseProfileAndSampleSets(doc, baseUrl)`.
- `SELECTORS.uploads`: Recording row containers, `/concerthall/music/<id>` links, dates, and pagination next-page links used by `parseUploadsList(doc, baseUrl)`.
- `SELECTORS.recording`: Title, composer, catalogue number, sample sets, VPO software, acoustics, live performance indicator, registration notes, description, tags, score/YouTube links, publication date, audio download/player URL, and MIDI download URL used by `parseRecordingDetail(doc, baseUrl, externalId)`.

Each section accepts an ordered array of CSS selectors (checked first-match-wins), and `parseProfileAndSampleSets` / `parseRecordingDetail` also fall back to label-based parsing of HTML `<table>` and `<dl>` rows.

### Updating a Selector

1. Open the relevant legacy `contrebombarde.com` page in your browser and right-click → **Inspect**.
2. Add the exact CSS selector to the top of the matching array in `SELECTORS` inside `src/parser.js`.
3. Reload the unpacked extension from `chrome://extensions` (or `about:debugging` in Firefox).

---

## Project Structure

```text
tools/browser-extension/
├── manifest.json        # Manifest V3 config (Chrome/Edge/Brave + Firefox gecko)
├── popup.html           # 3-step Warm Concert Hall UI
├── popup.css            # Styling (#faf8f5, #1c1917, #7c2d36, #b4833e)
├── README.md            # Setup & selector maintenance guide
└── src/
    ├── parser.js        # Pure ES module legacy HTML parser + centralized SELECTORS
    ├── api_client.js    # Contrebombarde Next /api/v1/import/* client
    └── popup.js         # Popup state, scanner, and pausable migration engine
```
