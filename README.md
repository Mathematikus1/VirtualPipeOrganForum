# Virtual Pipe Organ

A modern, cost-optimized, self-hostable **Virtual Pipe Organ (VPO) Concert Hall, Organ Sample Set Directory, and Community Forum** built with Django 5.2, Django Unfold Admin, vanilla JS soft-SPA navigation + persistent audio player, and an asynchronous FFmpeg audio pipeline.

---

## Architecture Highlights

Virtual Pipe Organ runs the exact same codebase from a single-machine local reference install to a central production deployment — database, hot storage, cold archival, email, OAuth, backups, and AI spam triage are switched purely via `.env`:

- **VM-Hosted Application, Zero Media Blobs in DB:** Django 5.2 + Gunicorn + WhiteNoise serve HTML views, full-text search, and signed upload/playback URLs. Audio files never live in PostgreSQL/SQLite or on the web container's disk in production.
- **External Hot Storage (`STORAGE_BACKEND=local|s3`):** Browsers upload directly to S3-compatible object storage (Cloudflare R2, Hetzner Object Storage, AWS S3, Backblaze B2, GCS Interop) via presigned `PUT` URLs, and listeners stream immutable **Opus (WebM)** + **AAC (M4A)** audio directly from object storage/CDN.
- **Verified Lossless FLAC Cold Archive (`COLD_ARCHIVE_BACKEND=local|sftp|s3`):** A resource-isolated background worker (`manage.py run_worker`) converts lossless uploads (`WAV`/`FLAC`/`AIFF`) to archival **FLAC**, pushes them to cold storage (local `data/cold_archive/`, Hetzner Storage Box over SFTP port 23 with pinned host keys/fingerprints, or secondary S3 bucket), and verifies **remote size + SHA-256 checksum** before deleting temporary raw uploads.
- **Audiophile Classical Policy:** EBU R128 loudness (`integrated_lufs`) and True Peak (`true_peak_db`) are **measured only** — dynamic range compression or peak-limiting is never applied to organ recordings. 400-bar waveform peaks are precomputed for instant Canvas scrubbing with optional linear ReplayGain.
- **Multi-Language UI (`en`, `de`, `fr`, `nl`, `pl`):** Defaults strictly to English when no preference is set; supports per-user profile language persistence and guest language selector across all templates (1,288 translated strings per catalog, pure-Python `extract_translations` / `compile_translations`).
- **Modern Account Security & Roles:** Optional email verification, OAuth 2.0 + PKCE (`Google`, `GitHub`, and generic `OIDC`), WebAuthn **Passkeys** (passwordless sign-in), **TOTP 2FA** + 10 single-use recovery codes for every user, and fine-grained roles (`User`, `Sample Owner / Producer`, `Statistics Viewer`, `Curator`, `Moderator`, `Admin`).
- **Defense-in-Depth & Anti-Spam:** Built-in self-hosted **ALTCHA** proof-of-work CAPTCHA (with expiration + single-use replay protection), optional Cloudflare Turnstile, honeypot/timing checks, disposable-email blocking, trusted-proxy IP rate limiting, **layered on-host TL0 spam triage** (0ms multilingual heuristics + pluggable `llama-cpp` local LLM / ONNX slot) for forum comments and DMs, hardened FFmpeg sandboxing, Pillow EXIF-stripping image sanitizer, and `manage.py check_production_safety`.

---

## Part A: Local Reference Quickstart

### Prerequisites
- Python **3.12+** (tested on 3.13)
- `ffmpeg` and `ffprobe` on `PATH` (e.g., `sudo apt install ffmpeg` or `brew install ffmpeg`)

### 1. One-Command Local Setup
Creates `.venv`, installs [requirements.txt](requirements.txt), copies `.env.example` to `.env`, runs migrations (SQLite WAL in `data/db.sqlite3`), and seeds an idempotent demo dataset with synthesized pipe-organ recordings, Opus/AAC streams, waveforms, LUFS measurements, verified FLAC cold archives, and sample supporter tiers:

```bash
./scripts/setup_local.sh
```

### 2. Start Web Server + Media Worker Together
Runs both `runserver 127.0.0.1:8000` and `run_worker --poll-interval 1.5 --purge-expired`, cleanly terminating both on `Ctrl-C`:

```bash
./scripts/dev.sh
```

Open **http://127.0.0.1:8000/** (admin console at **http://127.0.0.1:8000/admin/**).

### Demo Accounts (`[LOCAL/DEV ONLY]`)

| Username | Email | Password | Role | Trust Level |
| :--- | :--- | :--- | :--- | :--- |
| `admin` | `admin@virtual-pipe-organ.local` | `admin12345` | Admin (`is_staff`, `is_superuser`) | TL2 |
| `curator_hans` | `hans@virtual-pipe-organ.local` | `organ12345` | Curator | TL2 |
| `organist_claire` | `claire@virtual-pipe-organ.local` | `organ12345` | User (owns Caen & Friesach sample sets) | TL1 |

### Persistent Debug Logs
Both the web app and background media worker automatically write rotating UTF-8 log files (10 MB × 5 backups, configurable via `LOG_DIR` / `LOG_LEVEL` / `LOG_TO_FILES`):
- `data/logs/app.log` — general application events, auth, webhooks, spam triage
- `data/logs/error.log` — `ERROR+` tracebacks and failed requests (`django.request` 500s)
- `data/logs/worker.log` — FFmpeg transcode, FLAC archive, and purge worker job history

### Running Tests & Useful CLI Commands

```bash
# Run the full pytest test suite (100+ unit, security, i18n, and E2E tests)
.venv/bin/pytest

# Verify production configuration & backup safety before deployment
.venv/bin/python manage.py check_production_safety --strict

# Test the layered TL0 spam filter (heuristics + optional local llama-cpp LLM)
.venv/bin/python manage.py test_spam_filter "Your test message" --type comment --json

# Re-run demo seeder safely (idempotent; blocked when DEBUG=False)
.venv/bin/python manage.py seed_demo

# Process queued transcode/archive/purge jobs once and exit
.venv/bin/python manage.py run_worker --once --purge-expired

# Extract and compile i18n translation catalogs (no GNU gettext required)
.venv/bin/python manage.py extract_translations
.venv/bin/python manage.py compile_translations
```

### Optional On-Host Local LLM Spam Filter (`llama-cpp`)
Core dependencies live in [requirements.txt](requirements.txt) to keep base images lean. To enable Layer 2 on-host LLM triage for TL0 comments and DMs (no GPU required; ~400–550 MB RAM with `Qwen2.5-0.5B-Instruct-Q4_K_M.gguf`):

```bash
.venv/bin/pip install -r requirements-ai.txt
```
Set `SPAM_AI_BACKEND=llamacpp` and `SPAM_LLM_MODEL_PATH=/path/to/Qwen2.5-0.5B-Instruct-Q4_K_M.gguf` in `.env` (or override threshold and custom domain instructions in `/admin/` under **Site Configuration**).

---

## Part B: Scalable Central Hosting & Delete-Proof Backups

For production deployments, Virtual Pipe Organ uses **Caddy 2** (auto-TLS + HTTP/3), **Django + Gunicorn** (non-root container user `vpo`), **PostgreSQL 17** on an isolated `internal: true` Docker network (`pg_trgm` + `unaccent` search), a CPU/RAM-capped **FFmpeg worker**, S3-compatible **Hot Object Storage**, and **append-only / delete-isolated off-site backups**:

- **Launch tier (~$11/mo):** 1× Hetzner `CX23` + Cloudflare R2 (EU, $0 egress) + Hetzner Storage Box `BX11` (1 TB)
- **Growing tier (~$25–28/mo):** 1× Hetzner `CX33` + Cloudflare R2 (EU) + `BX11`/`BX21`
- **Heavy tier (~$85–106/mo):** Dedicated Web+DB VM (`CX43`) + separate FFmpeg Worker VM (`CX33`) + R2 + `BX21`/`BX31`

Key production deployment assets:
- **[docs/HOSTING_GUIDE.md](docs/HOSTING_GUIDE.md)** — provisioning, least-privilege role matrix, append-only Borg/Restic/S3 Object Lock backups, pre-launch `check_production_safety --strict` gate, and restore drills
- **[deploy/](deploy/)** — `Dockerfile`, `docker-compose.prod.yml`, `Caddyfile`, `deploy/env/*.env.example` (Hetzner+R2, Pure Hetzner EU, AWS S3, GCS), `deploy/systemd/`, `deploy/scripts/backup_db_to_storagebox.sh` (append-only + verified heartbeat), `deploy/scripts/prune_backups_admin.sh` (offline admin workstation pruning only), and `deploy/scripts/restore_db.sh`

---

## Implemented Features

- **Concert Hall & Discovery:** Direct-to-storage recording uploads (0..N sample sets, MIDI `.mid` validation, IMSLP/YouTube links, cover images, download toggle, license), Opus + AAC playback with persistent bottom player, interactive 400-bar waveform scrubbing, linear ReplayGain, EBU R128 LUFS / True Peak telemetry, Recitals, Playlists, Charts, deduplicated ≥30s verified play counts, and diacritic-tolerant search (SQLite FTS5 / PostgreSQL `unaccent` + `pg_trgm`).
- **Organ Sample Set Directory & Metadata Curation:** Structured dispositions (manuals, pedal keys, stops, ranks, acoustics, VPO compatibility), photo galleries, ownership tracking, **Sample Owner / Producer** role gating for sample-set creation/editing, Curator duplicate merging, and an Admin/Moderator **Free-Text Metadata Curation** dashboard (`/catalog/curation/freetext/`) to promote free-text composers/styles/seasons/tags into canonical dropdowns or merge typos.
- **Usage Statistics & Timelines (`/stats/`):** Interactive Canvas timelines (`7d`, `30d`, `90d`, `12m`, `All`), reaction breakdowns, and privacy-safe activity history for every user's recordings, for Sample Owners / Producers' instruments, and platform-wide for **Statistics Viewers**, Moderators, and Admins.
- **Community Forum & Messaging:** Auto-created recording & sample-set threads, nested reply trees, Markdown with strict `nh3` sanitization, admin-configurable curated reactions, in-app notifications, and Direct Messages with user blocking and TL0 spam quarantine.
- **Non-Profit Sponsorships (`/support/`):** Provider-agnostic adapter registry (`Open Collective`, `Stripe`, `Ko-fi`, `Liberapay`, `Manual/SEPA`) supporting multiple active providers simultaneously, HMAC-verified idempotent webhooks, supporter tier badges across the UI, and automatic bonus storage quota sync.
- **Legacy Contrebombarde Migration Toolkit (`/import/`):** Personal Import Token API (`/api/v1/import/*`), Manifest V3 Browser Extension ([tools/browser-extension/](tools/browser-extension/)), and zero-dependency Python CLI ([tools/cb_migrate/](tools/cb_migrate/)) to migrate user recordings, metadata, owned sample sets, and playlists from `contrebombarde.com`.
- **Account Security, Governance & Compliance:** Optional email verification, OAuth 2.0 + PKCE (`Google`, `GitHub`, generic `OIDC`), WebAuthn Passkeys, TOTP 2FA + recovery codes, unified moderation queue with safe spam nuke/restore, immutable audit logs, and GDPR account deletion/anonymization.
