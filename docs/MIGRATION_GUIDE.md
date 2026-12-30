# Contrebombarde Migration Guide

This guide explains how to migrate your **own** organist profile, owned sample sets, recordings (MP3/WAV/FLAC + optional MIDI), registration notes, and historical publication dates from legacy `contrebombarde.com` into **Virtual Pipe Organ**.

---

## 1. Why an Import API + Client-Side Tools?

Rather than asking you to hand over your legacy `contrebombarde.com` password to a remote server, Virtual Pipe Organ provides a dedicated **Import API** paired with two lightweight **client-side tools** that run on your own computer:

- **Zero password sharing:** Virtual Pipe Organ never sees your legacy password or cookies. Your browser or local CLI reads only your own logged-in pages directly from your machine.
- **Strict self-ownership:** Both the Browser Extension and Python CLI verify that you are signed in to your own legacy account and refuse to migrate recordings uploaded by other organists.
- **No browser CORS or server-proxy bottlenecks:** Audio and MIDI files upload directly from your computer to Virtual Pipe Organ hot storage (local signed URL in dev, S3/R2 presigned `PUT` URL in production), never buffering large audio blobs through the web server.
- **Respectful throttling:** Every request to legacy `contrebombarde.com` is paced politely (default **2.5 seconds** between requests) with an honest `User-Agent`, avoiding undue load on the legacy Concert Hall server.

---

## 2. Step 1 — Generate a Personal Import Token

Before running either migration tool, generate a short-lived Personal Import Token on Virtual Pipe Organ:

1. Sign in to your Virtual Pipe Organ account.
2. Open **`/import/`** (for example, `https://concert.example.org/import/`).
3. Click **Generate Personal Import Token** and copy the token immediately (it is shown only once and can be revoked at any time from `/import/`).

> [!WARNING]
> Treat your Personal Import Token like a temporary password. Do not commit it to git or share it publicly. Revoke it on `/import/` once your migration is finished.

---

## 3. Step 2A — Migrate with the Browser Extension (Recommended for 1–50 Recordings)

If you have a small-to-medium catalog or prefer a point-and-click workflow directly inside your browser without exporting cookies:

1. Load the unpacked extension from `tools/browser-extension/` in Chrome, Edge, Brave, or Firefox.
2. Sign in to your account on `https://www.contrebombarde.com` in a normal browser tab.
3. Click the **Contrebombarde Migrator** extension icon, enter your Virtual Pipe Organ server URL and Personal Import Token from Step 1, and confirm performance rights.
4. Migrate your profile & owned sample sets with one click, then select individual recordings or batch-migrate your uploads list directly from your active session.

---

## 4. Step 2B — Migrate Large Catalogs with the Python CLI (50–500+ Recordings)

For large catalogs, unattended overnight runs, or creating a **local archival backup** of all your audio, MIDI, and metadata alongside the migration, use the zero-dependency Python CLI in `tools/cb_migrate/`.

**Requirements:** Python **3.10+** only — **zero `pip install`** needed (100% Python standard library).

### 4.1 Export Your Legacy `cookies.txt`

1. Sign in to `https://www.contrebombarde.com` in your browser.
2. Export cookies for `contrebombarde.com` in **Netscape `cookies.txt`** format using a trusted local-only extension (such as *Get cookies.txt LOCALLY* for Chrome/Edge or *cookies.txt* for Firefox).
3. Save the file locally (e.g., `~/Downloads/cb_cookies.txt`) and restrict permissions:
   ```bash
   chmod 600 ~/Downloads/cb_cookies.txt
   ```
   *(The CLI cleanly handles `#HttpOnly_` prefixed lines, comment lines, and expired cookies.)*

> [!CAUTION]
> Delete `cb_cookies.txt` as soon as your migration is complete so your legacy session cookies are not left sitting on disk.

### 4.2 Run a Dry-Run First (Zero Uploads)

Verify authentication, ownership detection, and parsed metadata without uploading anything:

```bash
export CB_IMPORT_TOKEN="your-personal-import-token"

python3 -m tools.cb_migrate migrate \
  --server https://concert.example.org \
  --cookies ~/Downloads/cb_cookies.txt \
  --dry-run \
  --limit 3
```

*(You can pass `--token "..."` on the command line instead of `CB_IMPORT_TOKEN`, and `--profile-url https://www.contrebombarde.com/concerthall/user/YOUR_ID` if your profile URL cannot be auto-detected from the header.)*

### 4.3 Test with the First 3 Recordings

Once the dry-run output looks accurate, migrate just 3 tracks and inspect them on Virtual Pipe Organ:

```bash
python3 -m tools.cb_migrate migrate \
  --server https://concert.example.org \
  --cookies ~/Downloads/cb_cookies.txt \
  --limit 3 \
  --backup-dir ~/contrebombarde-backup \
  --confirm-rights
```

### 4.4 Run the Full Resumable Migration

Remove `--limit` to migrate your entire catalog. Progress is saved atomically after every track in `.cb_migrate_state.json`:

```bash
python3 -m tools.cb_migrate migrate \
  --server https://concert.example.org \
  --cookies ~/Downloads/cb_cookies.txt \
  --delay 2.5 \
  --backup-dir ~/contrebombarde-backup \
  --state-file .cb_migrate_state.json \
  --confirm-rights
```

If your internet drops or you press `Ctrl+C` midway through a 300-track catalog, simply run the exact same command again:
- Recordings already recorded in `.cb_migrate_state.json` **or** reported in `/api/v1/import/status/` (`existing_ids`) are skipped automatically.
- Previously failed tracks are retried cleanly.
- If `--backup-dir` is enabled, each track's audio, optional MIDI, and `metadata.json` are also archived locally under `<backup-dir>/<legacy_id>/`.

### Useful CLI Flags

| Flag | Description |
| :--- | :--- |
| `--server URL` | Base URL of your Virtual Pipe Organ instance (required). |
| `--token TOKEN` | Personal Import Token (or set `CB_IMPORT_TOKEN` env var). |
| `--cookies PATH` | Path to Netscape `cookies.txt` (required). |
| `--profile-url URL` | Explicit legacy profile URL (optional; auto-detected by default). |
| `--delay SECONDS` | Delay between legacy requests (default: `2.5` seconds). |
| `--backup-dir DIR` | Save local archival copies of audio, MIDI, and parsed `metadata.json`. |
| `--state-file PATH` | Checkpoint JSON file for resumable runs (default: `.cb_migrate_state.json`). |
| `--skip-profile` | Migrate recordings only; do not update profile or owned sample sets. |
| `--skip-recordings` | Migrate profile & owned sample sets only. |
| `--overwrite-profile` | Overwrite existing non-empty profile fields on Virtual Pipe Organ. |
| `--limit N` | Stop after migrating `N` new recordings. |
| `--dry-run` | Fetch and parse pages only; do not upload or modify server state. |
| `--confirm-rights` | Required for live runs; confirms you own performance/recording rights. |

---

## 5. How Imported Recordings Behave on Virtual Pipe Organ

The Import API is specifically tuned so migrating decades of recordings feels seamless for both the organist and the wider community:

- **Historical Date Preservation:** Each legacy upload date (`March 15, 2021`, `04/11/2020`, `2019-12-24`, etc.) is normalized to UTC ISO-8601 and passed as `original_published_at`. Your Concert Hall timeline and profile history preserve when you originally recorded and shared each piece rather than piling everything onto today's date.
- **Deferred Forum Threads (`suppress_auto_forum_topic: true`):** Migrating 150 historical recordings does **not** flood the community forum with 150 brand-new discussion threads. You can still open a forum discussion topic later for any specific recording whenever you want feedback.
- **Lower-Priority Background Transcoding:** Imported tracks enter the FFmpeg transcoding pipeline at a lower queue priority than fresh live uploads, ensuring newly performed recordings by other organists remain snappy while large catalog imports finish steadily in the background.
- **Idempotency & Deduplication:** Every imported recording is tagged with `external_source: "contrebombarde_legacy"` and its legacy numeric `external_source_id`. Re-running a migration will never create duplicate tracks.
- **Automatic Missing Sample Set Handling:** If your legacy profile or recording references a sample set not yet in the Virtual Pipe Organ catalog, `create_missing_sample_sets: true` ensures it is linked cleanly rather than dropping your metadata.

---

## 6. Verifying & Tuning HTML Selectors Offline (`parse-local`)

Legacy `contrebombarde.com` markup can vary across older pages or change over time. You can test and verify the parser offline in seconds without hitting any server or uploading anything.

### Step 1: Save 3 HTML Snapshots From Your Browser

While signed in to `https://www.contrebombarde.com`, open each of these 3 pages and choose **File → Save Page As → Webpage, HTML Only**:

1. **Your Profile page** → save as `my_profile.html`
2. **Your Uploads / Recordings list page** → save as `my_uploads.html`
3. **One Recording detail page** (ideally one with registration notes, IMSLP link, and a MIDI attachment) → save as `my_recording.html`

### Step 2: Run `parse-local` Offline

```bash
python3 -m tools.cb_migrate parse-local \
  --profile my_profile.html \
  --uploads my_uploads.html \
  --recording my_recording.html \
  --base-url https://www.contrebombarde.com
```

You can also test against the bundled fixtures right away:

```bash
python3 -m tools.cb_migrate parse-local \
  --profile tools/cb_migrate/fixtures/sample_profile.html \
  --uploads tools/cb_migrate/fixtures/sample_uploads.html \
  --recording tools/cb_migrate/fixtures/sample_recording.html
```

### Step 3: Tune Selectors if Needed

Inspect the printed JSON:
- Check `logged_in_user.logged_in`, `username`, `user_id`, and `profile_url`.
- Check `profile.owned_sample_sets` and `profile.uploads_url`.
- Check `uploads.items` and `uploads.next_page_url`.
- Check `recording.audio_url`, `midi_url`, `composer_name`, `sample_sets`, `registration_notes`, and `original_published_at`.

If any field is blank on your real snapshots, open [`tools/cb_migrate/parser.py`](../tools/cb_migrate/parser.py) and update the centralized `PATTERNS` dictionary at the top of the file (CSS classes, IDs, field label aliases, or URL regexes), then re-run `parse-local` until every field parses cleanly.
