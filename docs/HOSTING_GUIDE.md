# Virtual Pipe Organ — Production Hosting & Operations Guide

This runbook covers deploying, operating, scaling, and recovering **Virtual Pipe Organ** in production. The application uses the exact same codebase from local development to multi-VM production — switching databases, hot object storage, cold archives, and CAPTCHA providers is driven entirely through `.env`.

---

## 1. Architecture Overview

```text
                       ┌────────────────────────────┐
   HTTPS (443/80) ───▶ │   Caddy 2 (Auto-TLS / H3)  │
                       └─────────────┬──────────────┘
                                     │ HTTP :8000
                       ┌─────────────▼──────────────┐
                       │  Django + Gunicorn (web)   │ ──▶ WhiteNoise /static/
                       │  3 workers × 2 threads     │ ──▶ Presigned PUT / Public URLs
                       └──────┬──────────────┬──────┘
                              │              │
                  SQL / Queue │              │ Direct Browser Upload & Streaming
                              ▼              ▼
                  ┌──────────────────┐   ┌──────────────────────────────────┐
                  │  PostgreSQL 17   │   │ Hot Object Storage (S3 API)      │
                  │  pg_trgm+unaccent│   │ Cloudflare R2 (EU) / Hetzner S3  │
                  └────────▲─────────┘   │ / AWS S3 / Backblaze B2 / GCS    │
                           │             └─────────────────▲────────────────┘
                  Job Poll │                               │ Fetch raw upload /
                           │                               │ Push Opus + AAC + waveform
                  ┌────────┴─────────┐                     │
                  │  FFmpeg Worker   ├─────────────────────┘
                  │  1 vCPU / 512 MB │
                  └────────┬─────────┘
                           │ SFTP :23 (SHA-256 verified) or Secondary S3
                           ▼
                  ┌────────────────────────────────────────┐
                  │ Cold Archive & DB Backups              │
                  │ Hetzner Storage Box BX11/BX21 (1–5 TB) │
                  │  • Verified lossless FLAC masters      │
                  │  • Restic encrypted PostgreSQL dumps   │
                  └────────────────────────────────────────┘
```

**Key design principles:**
- **Zero audio blobs in PostgreSQL or on the web VM.** Browsers upload directly to S3-compatible hot storage via presigned URLs, and listeners stream immutable Opus/AAC files directly from object storage / CDN.
- **Resource-isolated FFmpeg worker.** `run_worker` is capped at `1.0 vCPU` and `512 MB RAM` (Docker `cpus`/`mem_limit` or systemd `Nice=15`, `IOSchedulingClass=idle`, `MemoryMax=512M`, `CPUQuota=100%`) so heavy FLAC/WAV transcodes never degrade web latency.
- **Verified cold archive.** Lossless FLAC masters are archived off-site with end-to-end size + SHA-256 verification before temporary raw uploads are purged.

---

## 2. Monthly TCO Tiers

Estimates assume **Hetzner Cloud EU** compute + **Cloudflare R2 (EU)** hot streaming (\$0 egress) + **Hetzner Storage Box** cold FLAC archive & restic DB backups (prices approximate EUR/USD equivalents, excluding VAT):

| Tier | Workload Profile | Compute & Database | Hot Storage (R2 EU) | Cold Archive & DB Backups | Est. Monthly TCO |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Launch** | Up to ~500 recordings, ~100–200 GB hot audio, single VM | 1× Hetzner `CX23` (2 vCPU, 4 GB RAM, 40 GB NVMe, 20 TB traffic) — ~\$4.50 | ~150 GB @ \$0.015/GB (\$0 egress) — ~\$2.25 | Hetzner Storage Box `BX11` (1 TB) — ~\$4.20 | **~\$11 / mo** |
| **Growing** | ~2,000–5,000 recordings, ~500 GB–1 TB hot audio, steady transcodes | 1× Hetzner `CX33` (4 vCPU, 8 GB RAM, 80 GB NVMe) — ~\$6.50 | ~600 GB–1 TB @ \$0.015/GB — ~\$9–15 | Hetzner Storage Box `BX11` (1 TB) or `BX21` (5 TB) — ~\$4.20–12 | **~\$25–28 / mo** |
| **Heavy** | 10,000+ recordings, 2–4 TB hot audio, concurrent uploads | Web+DB VM (`CX43`, 8 vCPU, 16 GB RAM) + Dedicated FFmpeg Worker VM (`CX33`/`CPX31`) over Hetzner Private Network — ~\$22–28 | 2.5–4 TB @ \$0.015/GB — ~\$38–60 | Hetzner Storage Box `BX21` (5 TB) or `BX31` (10 TB) — ~\$12–24 | **~\$85–106 / mo** |

> [!TIP]
> For a **100% EU-sovereign** stack without Cloudflare, replace R2 with **Hetzner Object Storage** (~€4.99/mo base including 1 TB storage + 1 TB egress) and use built-in **ALTCHA** (`deploy/env/hetzner-pure.env.example`).

---

## 3. Step-by-Step Provisioning: Hetzner Cloud EU + Cloudflare R2 (EU) + Storage Box

### Step 3.1: Provision Infrastructure
1. **Hetzner Cloud VM**: Create a `CX23` (Launch) or `CX33` (Growing) in **Falkenstein (`fsn1`)**, **Nuremberg (`nbg1`)**, or **Helsinki (`hel1`)** running **Ubuntu 24.04 LTS** or **Debian 12**. Attach a Hetzner Cloud Firewall allowing inbound TCP `22` (SSH), `80`, `443`, and UDP `443` (HTTP/3) only.
2. **DNS Records**:
   - Point `A` / `AAAA` for `concert.example.org` to your Hetzner VM IP.
   - *(R2 custom domain)* Attach `media.example.org` directly inside the Cloudflare R2 bucket settings (Cloudflare creates the DNS record automatically).
3. **Cloudflare R2 Bucket (EU)**:
   - Create bucket `virtual-pipe-organ-media-eu` with **Location Hint / Jurisdiction: European Union (EU)**.
   - Under **Settings → Public Access → Custom Domains**, connect `media.example.org`.
   - Under **Settings → CORS Policy**, allow direct browser `PUT` uploads from your site origin:
     ```json
     [
       {
         "AllowedOrigins": ["https://concert.example.org"],
         "AllowedMethods": ["GET", "HEAD", "PUT"],
         "AllowedHeaders": ["Content-Type"],
         "ExposeHeaders": ["ETag"],
         "MaxAgeSeconds": 3600
       }
     ]
     ```
   - Create an **R2 API Token** scoped strictly to Object Read & Write on `virtual-pipe-organ-media-eu`. Copy the **EU endpoint** (`https://<ACCOUNT_ID>.eu.r2.cloudflarestorage.com`), Access Key ID, and Secret Access Key.
4. **Hetzner Storage Box (`BX11`)**:
   - Order a `BX11` (1 TB) in the same region as your VM and enable **SSH Support** and **External Reachability** (if needed) in Hetzner Robot.
   - Generate a dedicated Ed25519 keypair on the VM and install the public key onto the Storage Box (port 23):
     ```bash
     sudo mkdir -p /etc/virtual-pipe-organ
     sudo ssh-keygen -t ed25519 -N "" -C "virtual-pipe-organ-storagebox" -f /etc/virtual-pipe-organ/storagebox_id_ed25519
     # Hetzner Storage Box accepts RFC4716/OpenSSH keys via install-ssh-key on port 23:
     ssh-copy-id -p 23 -s -i /etc/virtual-pipe-organ/storagebox_id_ed25519.pub uXXXXXX@uXXXXXX.your-storagebox.de
     # Verify SFTP connectivity:
     sftp -P 23 -i /etc/virtual-pipe-organ/storagebox_id_ed25519 uXXXXXX@uXXXXXX.your-storagebox.de <<< "ls"
     ```
5. **Cloudflare Turnstile** *(optional — skip if using self-hosted ALTCHA)*:
   - Create a Turnstile widget for `concert.example.org` and copy the Site Key and Secret Key.

### Step 3.2: Deploy with Docker Compose (Recommended)
Install Docker Engine + Compose plugin and `restic` on the VM:
```bash
curl -fsSL https://get.docker.com | sudo sh
sudo apt-get update && sudo apt-get install -y restic
```

Clone the repository and configure `.env`:
```bash
sudo mkdir -p /opt/virtual-pipe-organ
sudo chown "$USER:$USER" /opt/virtual-pipe-organ
git clone <your-repo-url> /opt/virtual-pipe-organ
cd /opt/virtual-pipe-organ

cp deploy/env/hetzner-r2.env.example .env
chmod 600 .env
# Edit .env and fill all CHANGE_ME secrets (DJANGO_SECRET_KEY, POSTGRES_PASSWORD, R2 keys, Storage Box host/user, RESTIC_PASSWORD)
nano .env
```

If using SFTP cold archive (`COLD_ARCHIVE_BACKEND=sftp`), pin the Storage Box host key and set permissions so the container user `vpo` (UID `10001`) can read both the SSH key and `known_hosts` file, then uncomment their volume mounts in `deploy/docker-compose.prod.yml` under `worker:` (and `web:` if admin download/verify is used):
```bash
sudo ssh-keyscan -p 23 -H uXXXXXX.your-storagebox.de | sudo tee /etc/virtual-pipe-organ/storagebox_known_hosts >/dev/null
sudo chown root:10001 /etc/virtual-pipe-organ/storagebox_id_ed25519 /etc/virtual-pipe-organ/storagebox_known_hosts
sudo chmod 640 /etc/virtual-pipe-organ/storagebox_id_ed25519 /etc/virtual-pipe-organ/storagebox_known_hosts
```

Start the stack, run migrations, and create the initial admin user:
```bash
docker compose -f deploy/docker-compose.prod.yml --env-file .env up -d --build
docker compose -f deploy/docker-compose.prod.yml --env-file .env exec web python manage.py migrate
docker compose -f deploy/docker-compose.prod.yml --env-file .env exec web python manage.py createsuperuser
docker compose -f deploy/docker-compose.prod.yml --env-file .env ps
```

Caddy automatically obtains and renews Let's Encrypt TLS certificates for `SITE_DOMAIN` on first request.

### Step 3.3: Bare-VM Deployment (Without Docker)
If you prefer running natively on Ubuntu/Debian with systemd:
1. Install system dependencies: `python3.13`, `python3.13-venv`, `postgresql-17`, `ffmpeg`, `caddy`, `restic`.
2. Create system user `vpo`, clone into `/opt/virtual-pipe-organ`, create `.venv`, install `requirements.txt`, and copy `deploy/env/hetzner-r2.env.example` to `/opt/virtual-pipe-organ/.env` (using `DATABASE_URL=postgres://virtual_pipe_organ:<PASS>@127.0.0.1:5432/virtual_pipe_organ` and `COLD_SFTP_PRIVATE_KEY_PATH=/etc/virtual-pipe-organ/storagebox_id_ed25519`).
3. Enable `pg_trgm` and `unaccent` (see Section 6), run `manage.py migrate` and `manage.py collectstatic --noinput` as `vpo`.
4. Install the systemd units and Caddyfile:
   ```bash
   sudo cp deploy/systemd/virtual-pipe-organ-web.service /etc/systemd/system/
   sudo cp deploy/systemd/virtual-pipe-organ-worker.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now virtual-pipe-organ-web virtual-pipe-organ-worker
   ```
   In `/etc/caddy/Caddyfile`, replace `reverse_proxy web:8000` with `reverse_proxy 127.0.0.1:8000` and `/srv/uploads_small` with `/opt/virtual-pipe-organ/data/uploads_small`, then reload Caddy.

### Pre-Launch Production Safety Gate

Before opening ports `80`/`443` or pointing public DNS to your server, complete every item in this mandatory launch gate:

1. **Lock down `.env` file permissions** so secrets cannot be read by other local accounts:
   ```bash
   chmod 600 /opt/virtual-pipe-organ/.env
   ```
2. **Pin your Hetzner Storage Box SSH host keys** (preventing MITM / TOFU drift for both SFTP cold archive and `restic`/SFTP database backups):
   ```bash
   sudo ssh-keyscan -p 23 -H uXXXXXX.your-storagebox.de | sudo tee /etc/virtual-pipe-organ/storagebox_known_hosts >/dev/null
   sudo chown root:10001 /etc/virtual-pipe-organ/storagebox_known_hosts
   sudo chmod 640 /etc/virtual-pipe-organ/storagebox_known_hosts

   # Inspect the SHA-256 fingerprint and verify it against Hetzner Robot
   # (optionally paste it into COLD_SFTP_HOST_KEY_FINGERPRINT in .env):
   ssh-keygen -lf /etc/virtual-pipe-organ/storagebox_known_hosts
   ```
   Ensure `.env` points `COLD_SFTP_KNOWN_HOSTS_PATH=/run/secrets/storagebox_known_hosts` (mounted read-only in `deploy/docker-compose.prod.yml`) and `BACKUP_KNOWN_HOSTS_PATH=/etc/virtual-pipe-organ/storagebox_known_hosts` for host-level backup/restore scripts.
3. **Run the automated Django production safety check (`--strict`)** and confirm it exits with status `0` before exposing the service to the public internet:
   ```bash
   # Docker Compose:
   docker compose -f deploy/docker-compose.prod.yml --env-file .env exec web \
       python manage.py check_production_safety --strict

   # Bare-VM:
   python manage.py check_production_safety --strict
   ```
   `check_production_safety --strict` verifies that `DJANGO_DEBUG=false`, no `CHANGE_ME` / dev-default secrets (`DJANGO_SECRET_KEY`, `ALTCHA_HMAC_KEY`, `POSTGRES_PASSWORD`, storage/CAPTCHA credentials) remain, HTTPS/cookie/CSRF/proxy settings (`TRUSTED_PROXY_COUNT`) are properly configured, SFTP host-key pinning is enabled when `COLD_ARCHIVE_BACKEND=sftp`, and an off-site database backup target is configured in append-only mode (`DB_BACKUP_APPEND_ONLY=true`) with a fresh verified heartbeat (`DB_BACKUP_HEARTBEAT_PATH` <= `DB_BACKUP_MAX_AGE_HOURS`). Resolve every reported error or warning before opening public traffic.

---

## 4. Switching Storage Providers via `.env`

Hot storage uses a single S3-compatible client (`apps/media_pipeline/storage.py` → `S3Storage`). Ready-to-fill templates live in `deploy/env/`:
- `deploy/env/hetzner-r2.env.example`
- `deploy/env/hetzner-pure.env.example`
- `deploy/env/aws-s3.env.example`
- `deploy/env/gcs.env.example`

| Provider | `S3_ENDPOINT_URL` | `S3_REGION_NAME` | `S3_ADDRESSING_STYLE` | `S3_PUBLIC_BASE_URL` | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Cloudflare R2 (EU)** | `https://<ACCOUNT_ID>.eu.r2.cloudflarestorage.com` | `auto` | `path` | `https://media.example.org` | Use `path` so `*.eu.r2.cloudflarestorage.com` TLS cert matches. \$0 egress. |
| **Hetzner Object Storage** | `https://fsn1.your-objectstorage.com` *(or `nbg1`/`hel1`)* | `fsn1` | `virtual` | `https://<bucket>.fsn1.your-objectstorage.com` | Set CORS on bucket for direct `PUT` uploads. 100% EU sovereign. |
| **AWS S3 + CloudFront** | *(leave blank)* | `eu-central-1` | `virtual` | `https://media.example.org` | Native AWS endpoint resolution; CloudFront OAC recommended. |
| **Backblaze B2** | `https://s3.eu-central-003.backblazeb2.com` | `eu-central-003` | `path` | `https://media.example.org` *(DNS-Only or BunnyCDN)* | Match region prefix to your B2 bucket endpoint. |
| **Google Cloud Storage** | `https://storage.googleapis.com` | `auto` | `path` | `https://storage.googleapis.com/<bucket>` | Enable GCS S3 Interoperability HMAC keys (`GOOG1E...`). |

**Migrating existing hot media between S3 providers:**
1. Sync objects bucket-to-bucket using `rclone sync src_s3:old-bucket dst_s3:new-bucket --fast-list`.
2. Update the `S3_*` variables in `.env` and restart `web` and `worker`.
3. No database migration is required — the database stores relative object keys, never provider URLs.

---

## 5. Cloudflare Terms of Service Rules (Media Streaming)

If you use Cloudflare DNS or R2, follow these rules strictly to avoid account suspension under the **Cloudflare Self-Serve Subscription Agreement (Section 2.8 / CDN Terms)**:

- **Cloudflare R2 Custom Domain (`media.example.org` attached to an R2 bucket): PERMITTED.** Serving audio, Opus/AAC streams, waveforms, and large downloadable files through an R2 Custom Domain is explicitly supported by Cloudflare with zero egress fees.
- **Third-Party Object Storage (Hetzner Object Storage, AWS S3, Backblaze B2, GCS): MUST USE DNS-ONLY (GRAY CLOUD).** Never enable Cloudflare's orange-cloud CDN proxy on a custom domain fronting non-R2 audio buckets. Set the CNAME record to **DNS Only (gray cloud)** so traffic flows directly from listeners to Hetzner/S3/B2 (or use an audio-permitted CDN such as AWS CloudFront or BunnyCDN).
- **Main Application Domain (`concert.example.org`):** Serving HTML/CSS/JS/JSON behind Caddy directly (gray cloud) is simplest and avoids double-TLS/upload-size limits (Cloudflare Free caps proxied uploads at 100 MB, which would break local fallback uploads up to 300 MB).

---

## 6. PostgreSQL Extensions (`pg_trgm` + `unaccent`)

Virtual Pipe Organ uses PostgreSQL's `pg_trgm` (fuzzy trigram search for composers, works, and organs) and `unaccent` (diacritic-insensitive matching, e.g., `Franck`, `Duruflé`, `Saint-Saëns`).

- **Fresh Docker Compose installs:** Automatically enabled at container initialization via `deploy/postgres/init-extensions.sql`.
- **Existing, bare-VM, or managed PostgreSQL databases:** Run once as a superuser (or `rds_superuser`) against the application database:
  ```sql
  CREATE EXTENSION IF NOT EXISTS pg_trgm;
  CREATE EXTENSION IF NOT EXISTS unaccent;
  ```
  Verify on Docker Compose:
  ```bash
  docker compose -f deploy/docker-compose.prod.yml --env-file .env exec db \
      psql -U virtual_pipe_organ -d virtual_pipe_organ -c "\dx"
  ```

---

## 7. Scaling from 1 VM to a Dedicated FFmpeg Worker VM (Hetzner Private Network)

Because hot media lives in S3/R2 and cold masters live on the Storage Box, the worker is **completely stateless** and needs **no shared filesystem (no NFS)** with the web VM. It only needs TCP access to PostgreSQL over a private network.

1. **Create a Hetzner Private Network** (e.g. `10.10.0.0/16`) and attach both the **Web+DB VM** (`10.10.0.2`) and the new **Worker VM** (`10.10.0.3`).
2. **Expose PostgreSQL privately on the Web+DB VM**:
   - In `docker-compose.prod.yml`, bind Postgres strictly to the private interface (never `0.0.0.0`):
     ```yaml
     db:
       ports:
         - "10.10.0.2:5432:5432"
     ```
   - Restrict Hetzner Cloud Firewall / `ufw` so port `5432` is reachable **only** from `10.10.0.3/32` (enable SSL/TLS on Postgres if crossing untrusted networks).
3. **Disable the local worker on the Web+DB VM**:
   ```bash
   docker compose -f deploy/docker-compose.prod.yml --env-file .env up -d --scale worker=0
   ```
4. **Start the dedicated Worker VM (`10.10.0.3`)**:
   - Copy `.env` to the Worker VM, point `DATABASE_URL` to `postgres://virtual_pipe_organ:<PASS>@10.10.0.2:5432/virtual_pipe_organ`, mount the Storage Box SSH key, and raise `TRANSCODE_FFMPEG_THREADS=2` (or `4` on a dedicated 4-vCPU VM).
   - Start **only** the `worker` service (or `virtual-pipe-organ-worker.service` on bare-VM):
     ```bash
     docker compose -f deploy/docker-compose.prod.yml --env-file .env up -d --no-deps worker
     ```
   - You can safely run multiple worker VMs simultaneously: job claiming uses atomic database locking (`FOR UPDATE SKIP LOCKED` on PostgreSQL) so no two workers transcode the same recording.

---

## 8. Least-Privilege Access & Delete-Proof Backup Architecture

To contain blast radius if the application or production VM is ever compromised, Virtual Pipe Organ enforces strict runtime isolation and **delete-isolated (append-only) off-site backups** so credentials capable of deleting historical backups **never exist on the production VM**.

### 8.1 Runtime & Credential Least-Privilege Boundaries
- **Non-root container & service user:** Both `web` and `worker` run as the unprivileged `vpo` user (UID `10001`), with SSH keys and pinned `known_hosts` mounted read-only (`/run/secrets/...:ro`).
- **Isolated database network:** PostgreSQL is attached exclusively to the `db_internal` Docker network (`internal: true`) — it has zero direct internet egress and is unreachable from Caddy (`frontend`).
- **Four strictly separated credential domains (never share keys across roles):**
  1. **Hot media storage (`S3_*`):** API token / IAM key scoped strictly to read/write on the hot streaming bucket.
  2. **Cold lossless FLAC archive (`COLD_SFTP_*` / `COLD_S3_*`):** Dedicated Storage Box sub-account or separate archive bucket used by the worker to archive verified FLAC masters.
  3. **Off-site database backups (`BORG_REPO` / `RESTIC_REPOSITORY` + `BACKUP_SSH_KEY_PATH`):** Dedicated **append-only / write-only** account that can create and verify new backups, but **cannot delete or prune** existing snapshots.
  4. **Application RBAC roles:** Web/forum roles (guest, verified organist, curator, admin/superuser) are managed strictly inside Django and hold zero access to infrastructure or backup credentials.

### 8.2 Eliminating Backup Deletion Privileges from the Production VM

`deploy/scripts/backup_db_to_storagebox.sh` defaults to `DB_BACKUP_APPEND_ONLY=true` and **never** runs `restic forget --prune`, `borg prune`, or `borg compact` from the production VM. Enforce delete isolation on the storage backend itself:

| Backend | How to Prevent the Production VM from Deleting Backups | How Retention Pruning Runs |
| :--- | :--- | :--- |
| **Hetzner Storage Box (Recommended)** | 1. Create a dedicated sub-account (e.g. `uXXXXXX-sub1`) with its own SSH key (`BACKUP_SSH_KEY_PATH=/etc/virtual-pipe-organ/storagebox_dbbackup_id_ed25519`).<br>2. Restrict the VM's public key in the sub-account's `~/.ssh/authorized_keys` with an SSH forced command:<br>• **BorgBackup (`BORG_REPO`):** `command="borg serve --restrict-to-path /home/uXXXXXX-sub1/borg-repo --append-only",restrict ssh-ed25519 ...`<br>• **Restic (`RESTIC_REPOSITORY=rclone:...`):** `command="rclone serve restic --stdio --append-only /home/uXXXXXX-sub1/restic-repo",restrict ssh-ed25519 ...` (or Restic REST server with `--append-only`).<br>3. Enable **Hetzner Automated Read-Only ZFS Snapshots** in Hetzner Robot (hourly/daily/weekly) — immutable even if an SSH key is stolen. | Keep a separate **unrestricted admin SSH key** strictly on an offline/separate admin workstation (never on the VM) and run `./deploy/scripts/prune_backups_admin.sh` weekly/monthly. |
| **AWS S3 / Backblaze B2 / Scaleway** | 1. Create a dedicated DB-backup bucket with **Bucket Versioning** and **S3 Object Lock (Compliance Mode)** enabled.<br>2. Issue a separate write-only IAM key for the VM allowing `s3:PutObject`, `s3:GetObject`, `s3:ListBucket` on that bucket, with an **explicit `Deny`** on `s3:DeleteObject*`, `s3:PutObjectRetention`, and `s3:BypassGovernanceRetention`. | Bucket lifecycle / Object Lock expiration handles immutability; run `./deploy/scripts/prune_backups_admin.sh` from an admin workstation with a separate admin IAM key once lock retention expires. |
| **Cloudflare R2 / Google Cloud Storage (GCS)** | 1. Store DB backups in a **dedicated backup bucket** completely separate from hot/cold media.<br>2. On **GCS**: enable **Bucket Retention Policy + Bucket Lock** (immutable retention window) and grant the VM's backup HMAC service account only `roles/storage.objectCreator` + `roles/storage.objectViewer` (never `objectAdmin`/delete).<br>3. On **R2**: use a separate backup bucket with scoped token + pair with an append-only Restic REST server or Borg Storage Box if strict immutable retention is required. | Run `./deploy/scripts/prune_backups_admin.sh` from a separate admin workstation with an admin service account after the retention lock expires. |

> [!IMPORTANT]
> **Automated verification in `check_production_safety`:** Every successful run of `deploy/scripts/backup_db_to_storagebox.sh` atomically writes a verified heartbeat file (`DB_BACKUP_HEARTBEAT_PATH`, default `data/db_backup_heartbeat.json`). Running `python manage.py check_production_safety` verifies:
> 1. `db_backup_configured`: an off-site backup target (`BORG_REPO`, `RESTIC_REPOSITORY`, or `DB_BACKUP_TARGET`) is set with no placeholders, and the heartbeat JSON is valid and newer than `DB_BACKUP_MAX_AGE_HOURS` (default `36` hours).
> 2. `db_backup_delete_isolation`: `DB_BACKUP_APPEND_ONLY=true` is enabled so the production VM does not execute destructive prune/compact operations.

---

## 9. Disaster Recovery & Testing Backups on Storage Box

### 9.1 Automated Nightly Backups & Out-of-Band Admin Pruning
Install the sample schedule from `deploy/scripts/cron.example`:
```bash
# Test a manual append-only backup first and verify exit code 0 + heartbeat JSON:
ENV_FILE=/opt/virtual-pipe-organ/.env /opt/virtual-pipe-organ/deploy/scripts/backup_db_to_storagebox.sh
cat /opt/virtual-pipe-organ/data/db_backup_heartbeat.json
```
The production VM backup script performs:
1. `pg_dump --format=custom --compress=6 --no-owner --no-acl`
2. Local archive integrity check (`pg_restore --list`)
3. Client-side encrypted append-only upload via `borg create --compression zstd,6` (`BORG_REPO`) or `restic backup` (`RESTIC_REPOSITORY`, supporting `rclone:`, `sftp:`, `s3:`, and `rest:`) — or OpenSSL AES-256-CBC + SHA-256 read-back over SFTP if neither is available
4. Remote integrity verification (`borg check --archives-only --last 1` or `restic check --read-data-subset=5%`)
5. Atomic write of `data/db_backup_heartbeat.json` (`chmod 644`) for `check_production_safety`

**Out-of-band retention pruning (run ONLY from your separate admin workstation — NEVER on the production VM):**
```bash
# Dry-run first to inspect what will be pruned (7 daily, 4 weekly, 12 monthly):
ADMIN_BACKUP_SSH_KEY_PATH=~/.ssh/storagebox_admin_id_ed25519 \
  ADMIN_BORG_REPO="ssh://uXXXXXX-sub1@uXXXXXX.your-storagebox.de:23/./borg-repo" \
  ADMIN_BORG_PASSPHRASE="..." \
  ./deploy/scripts/prune_backups_admin.sh --dry-run

# Apply retention pruning, compact freed segments, and run full integrity check:
ADMIN_BACKUP_SSH_KEY_PATH=~/.ssh/storagebox_admin_id_ed25519 \
  ADMIN_BORG_REPO="ssh://uXXXXXX-sub1@uXXXXXX.your-storagebox.de:23/./borg-repo" \
  ADMIN_BORG_PASSPHRASE="..." \
  ./deploy/scripts/prune_backups_admin.sh
```

> [!CAUTION]
> Store `BORG_PASSPHRASE` / `RESTIC_PASSWORD`, the off-VM admin prune SSH key, and `DJANGO_SECRET_KEY` in an off-server password manager. Without the repository passphrase, encrypted off-site snapshots cannot be decrypted.

### 9.2 Non-Destructive Restore Drill (Run Monthly)
Always test backups into a scratch database so you never discover a broken backup during an outage:
```bash
# 1. List snapshots stored on Hetzner Storage Box
ENV_FILE=/opt/virtual-pipe-organ/.env ./deploy/scripts/restore_db.sh --list

# 2. Restore latest snapshot into a scratch database without touching production
ENV_FILE=/opt/virtual-pipe-organ/.env ./deploy/scripts/restore_db.sh \
    --snapshot latest \
    --target-db virtual_pipe_organ_dr_test \
    --create-db \
    --clean \
    --yes

# 3. Inspect row counts, then drop the scratch DB
docker compose -f deploy/docker-compose.prod.yml --env-file .env exec db \
    psql -U virtual_pipe_organ -d virtual_pipe_organ_dr_test -c "SELECT count(*) FROM recordings_recording;"
docker compose -f deploy/docker-compose.prod.yml --env-file .env exec db \
    psql -U virtual_pipe_organ -d postgres -c "DROP DATABASE virtual_pipe_organ_dr_test;"
```

### 9.3 Full Server Rebuild (Bare-Metal Recovery)
If the primary VM is lost completely:
1. Provision a fresh Hetzner VM and restore `.env` + `/etc/virtual-pipe-organ/storagebox_id_ed25519` from your password manager / vault.
2. Clone the repository and start only PostgreSQL (`docker compose -f deploy/docker-compose.prod.yml --env-file .env up -d db`).
3. Restore the latest database snapshot:
   ```bash
   ENV_FILE=/opt/virtual-pipe-organ/.env ./deploy/scripts/restore_db.sh --snapshot latest --clean
   ```
4. Start the full stack (`docker compose -f deploy/docker-compose.prod.yml --env-file .env up -d --build`).
5. All hot Opus/AAC streams remain intact on R2/S3, and all verified lossless FLAC masters remain intact on the Hetzner Storage Box — zero audio files are lost.
