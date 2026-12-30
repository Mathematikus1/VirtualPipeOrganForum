#!/usr/bin/env bash
# ==============================================================================
# Virtual Pipe Organ — Delete-Isolated, Encrypted PostgreSQL Backup
# ==============================================================================
# Features:
#   - Supports both Docker Compose PostgreSQL (`db` service) and bare-VM Postgres
#   - Uses `pg_dump --format=custom --no-owner --no-acl` and verifies the dump
#     locally with `pg_restore --list` before pushing off-site
#   - Append-only / delete-isolated by default (`DB_BACKUP_APPEND_ONLY=true`):
#     NEVER runs `restic forget --prune`, `borg prune`, or `borg compact` from
#     the production VM. Retention pruning runs out-of-band from a separate
#     admin workstation via `deploy/scripts/prune_backups_admin.sh`.
#   - Supported off-site backends (`BACKUP_TOOL=auto|borg|restic|sftp`):
#       1. `borg`   — BorgBackup (`zstd,6`) over SSH to an append-only Hetzner
#                     Storage Box sub-account (`borg serve --append-only`)
#       2. `restic` — Client-side AEAD-encrypted snapshots to `rclone:`,
#                     `sftp:`, `s3:`, or `rest:` append-only/Object-Lock repos
#       3. `sftp`   — Fallback: OpenSSL AES-256-CBC (PBKDF2) + `.sha256` over
#                     SFTP (port 23) with end-to-end read-back verification
#   - Writes an atomic JSON heartbeat on success to `DB_BACKUP_HEARTBEAT_PATH`
#     for verification by `python manage.py check_production_safety`.
#
# Environment variables (loaded from ENV_FILE or repo `.env`):
#   DATABASE_URL               Postgres connection URL (bare-VM mode)
#   POSTGRES_DB / USER         Postgres DB/user (Docker Compose mode)
#   DB_BACKUP_APPEND_ONLY      Default: true (skip prune/compact on prod VM)
#   DB_BACKUP_HEARTBEAT_PATH   Default: <repo>/data/db_backup_heartbeat.json
#   BORG_REPO                  e.g. ssh://uXXXXXX-sub1@uXXXXXX.your-storagebox.de:23/./borg-repo
#   BORG_PASSPHRASE            Borg encryption passphrase (or BORG_PASSCOMMAND)
#   RESTIC_REPOSITORY          e.g. rclone:storagebox-appendonly:restic | s3:... | sftp:...
#   RESTIC_PASSWORD            Encryption password (or set RESTIC_PASSWORD_FILE)
#   BACKUP_SSH_KEY_PATH        Dedicated SSH key for DB backups (defaults to COLD_SFTP_PRIVATE_KEY_PATH)
#   BACKUP_KNOWN_HOSTS_PATH    Pinned SSH known_hosts file (recommended for StrictHostKeyChecking=yes)
#   COLD_SFTP_HOST / PORT / USERNAME / REMOTE_ROOT  (for sftp fallback)
#   BACKUP_ENCRYPTION_PASSPHRASE  (for sftp fallback; defaults to RESTIC_PASSWORD)
#   BACKUP_TOOL                auto (default) | borg | restic | sftp
#   DB_MODE                    auto (default) | docker | native
#   COMPOSE_FILE               Path to docker-compose.prod.yml
#   RESTIC_CHECK_SUBSET        Default: 5% (set to 100% for full monthly audit)
#
# Usage:
#   ./deploy/scripts/backup_db_to_storagebox.sh
#   ENV_FILE=/opt/virtual-pipe-organ/.env ./deploy/scripts/backup_db_to_storagebox.sh

set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

ENV_FILE="${ENV_FILE:-}"
if [[ -z "${ENV_FILE}" ]]; then
    if [[ -f "${REPO_ROOT}/.env" ]]; then
        ENV_FILE="${REPO_ROOT}/.env"
    elif [[ -f "/opt/virtual-pipe-organ/.env" ]]; then
        ENV_FILE="/opt/virtual-pipe-organ/.env"
    fi
fi

log() {
    printf '[%s] [backup] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

die() {
    printf '[%s] [backup] ERROR: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
    exit 1
}

check_env_file_permissions() {
    local file="$1"
    local mode=""
    if mode="$(stat -L -c '%a' "${file}" 2>/dev/null)"; then
        :
    elif mode="$(stat -L -f '%Lp' "${file}" 2>/dev/null)"; then
        :
    fi
    if [[ -n "${mode}" && "${mode}" =~ ^[0-7]+$ ]]; then
        if (( (8#${mode} & 0002) != 0 )); then
            die "Refusing to load world-writable env file '${file}' (mode ${mode}); run chmod 600 '${file}'"
        fi
    fi
}

load_env_file() {
    local file="$1"
    [[ -f "${file}" ]] || return 0
    check_env_file_permissions "${file}"
    while IFS= read -r line || [[ -n "${line}" ]]; do
        line="${line%$'\r'}"
        [[ -z "${line}" || "${line}" =~ ^[[:space:]]*# ]] && continue
        if [[ "${line}" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            local key="${BASH_REMATCH[1]}"
            local val="${BASH_REMATCH[2]}"
            # Allowlist only Virtual Pipe Organ backup variables (never PATH, LD_PRELOAD, BASH_ENV, BORG_RSH, BORG_PASSCOMMAND, etc.)
            case "${key}" in
                DATABASE_URL|POSTGRES_DB|POSTGRES_USER|POSTGRES_PASSWORD|\
                DB_MODE|BACKUP_TOOL|DB_BACKUP_APPEND_ONLY|DB_BACKUP_HEARTBEAT_PATH|\
                COMPOSE_FILE|DB_SERVICE|SITE_DOMAIN|\
                KEEP_DAILY|KEEP_WEEKLY|KEEP_MONTHLY|\
                BORG_REPO|BORG_PASSPHRASE|\
                RESTIC_REPOSITORY|RESTIC_PASSWORD|RESTIC_PASSWORD_FILE|RESTIC_CHECK_SUBSET|\
                BACKUP_SSH_KEY_PATH|BACKUP_KNOWN_HOSTS_PATH|BACKUP_ENCRYPTION_PASSPHRASE|\
                COLD_SFTP_HOST|COLD_SFTP_PORT|COLD_SFTP_USERNAME|COLD_SFTP_REMOTE_ROOT|\
                COLD_SFTP_PRIVATE_KEY_PATH|COLD_SFTP_KNOWN_HOSTS_PATH|\
                AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_DEFAULT_REGION|RCLONE_CONFIG)
                    ;;
                *)
                    continue
                    ;;
            esac
            # Strip matching surrounding single or double quotes
            if [[ "${val}" =~ ^\"(.*)\"$ ]]; then
                val="${BASH_REMATCH[1]}"
            elif [[ "${val}" =~ ^\'(.*)\'$ ]]; then
                val="${BASH_REMATCH[1]}"
            fi
            # Preserve explicit environment overrides passed by the caller
            if [[ -z "${!key+x}" ]]; then
                export "${key}=${val}"
            fi
        fi
    done < "${file}"
}

if [[ -n "${ENV_FILE}" && -f "${ENV_FILE}" ]]; then
    load_env_file "${ENV_FILE}"
fi

# Defaults after .env load
DB_MODE="${DB_MODE:-auto}"
BACKUP_TOOL="${BACKUP_TOOL:-auto}"
DB_BACKUP_APPEND_ONLY="${DB_BACKUP_APPEND_ONLY:-true}"
DB_BACKUP_HEARTBEAT_PATH="${DB_BACKUP_HEARTBEAT_PATH:-${REPO_ROOT}/data/db_backup_heartbeat.json}"
COMPOSE_FILE="${COMPOSE_FILE:-${REPO_ROOT}/deploy/docker-compose.prod.yml}"
DB_SERVICE="${DB_SERVICE:-db}"
POSTGRES_DB="${POSTGRES_DB:-virtual_pipe_organ}"
POSTGRES_USER="${POSTGRES_USER:-virtual_pipe_organ}"
COLD_SFTP_PORT="${COLD_SFTP_PORT:-23}"
BACKUP_SSH_KEY_PATH="${BACKUP_SSH_KEY_PATH:-${COLD_SFTP_PRIVATE_KEY_PATH:-}}"
RESTIC_CHECK_SUBSET="${RESTIC_CHECK_SUBSET:-5%}"
KEEP_DAILY="${KEEP_DAILY:-7}"
KEEP_WEEKLY="${KEEP_WEEKLY:-4}"
KEEP_MONTHLY="${KEEP_MONTHLY:-12}"

# Resolve relative heartbeat paths against REPO_ROOT for consistency with Django DATA_DIR
if [[ -n "${DB_BACKUP_HEARTBEAT_PATH}" && "${DB_BACKUP_HEARTBEAT_PATH}" != /* ]]; then
    DB_BACKUP_HEARTBEAT_PATH="${REPO_ROOT}/${DB_BACKUP_HEARTBEAT_PATH}"
fi

# Normalize DB_BACKUP_APPEND_ONLY to strict "true" or "false"
case "${DB_BACKUP_APPEND_ONLY,,}" in
    1|true|yes|on)
        DB_BACKUP_APPEND_ONLY="true"
        ;;
    0|false|no|off)
        DB_BACKUP_APPEND_ONLY="false"
        ;;
    *)
        die "Invalid DB_BACKUP_APPEND_ONLY: '${DB_BACKUP_APPEND_ONLY}' (expected true|false)"
        ;;
esac

validate_pg_ident() {
    local label="$1"
    local val="$2"
    [[ "${val}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || \
        die "Invalid ${label}: '${val}' (must match ^[A-Za-z_][A-Za-z0-9_]*$)"
}

validate_safe_path() {
    local label="$1"
    local val="$2"
    [[ -n "${val}" ]] || return 0
    if [[ "${val}" == -* || "${val}" =~ [[:space:]] || "${val}" == *\\* || "${val}" == *\"* || "${val}" == *\'* || "${val}" == *\** || "${val}" == *\?* || "${val}" == *\[* || "${val}" == *\]* ]]; then
        die "Invalid ${label}: must not start with '-' or contain whitespace, quotes, backslashes, or glob characters"
    fi
}

validate_pg_ident "POSTGRES_DB" "${POSTGRES_DB}"
validate_pg_ident "POSTGRES_USER" "${POSTGRES_USER}"
[[ "${COLD_SFTP_PORT}" =~ ^[0-9]+$ ]] || die "Invalid COLD_SFTP_PORT: '${COLD_SFTP_PORT}'"
[[ "${KEEP_DAILY}" =~ ^[0-9]+$ ]] || die "Invalid KEEP_DAILY: '${KEEP_DAILY}'"
[[ "${KEEP_WEEKLY}" =~ ^[0-9]+$ ]] || die "Invalid KEEP_WEEKLY: '${KEEP_WEEKLY}'"
[[ "${KEEP_MONTHLY}" =~ ^[0-9]+$ ]] || die "Invalid KEEP_MONTHLY: '${KEEP_MONTHLY}'"
validate_safe_path "BACKUP_SSH_KEY_PATH" "${BACKUP_SSH_KEY_PATH}"
validate_safe_path "DB_BACKUP_HEARTBEAT_PATH" "${DB_BACKUP_HEARTBEAT_PATH}"

if [[ -n "${BACKUP_KNOWN_HOSTS_PATH:-}" ]]; then
    validate_safe_path "BACKUP_KNOWN_HOSTS_PATH" "${BACKUP_KNOWN_HOSTS_PATH}"
    [[ -f "${BACKUP_KNOWN_HOSTS_PATH}" ]] || \
        die "Pinned known_hosts file not found at BACKUP_KNOWN_HOSTS_PATH: ${BACKUP_KNOWN_HOSTS_PATH}"
elif [[ -n "${COLD_SFTP_KNOWN_HOSTS_PATH:-}" && -f "${COLD_SFTP_KNOWN_HOSTS_PATH}" ]]; then
    BACKUP_KNOWN_HOSTS_PATH="${COLD_SFTP_KNOWN_HOSTS_PATH}"
    validate_safe_path "BACKUP_KNOWN_HOSTS_PATH" "${BACKUP_KNOWN_HOSTS_PATH}"
else
    BACKUP_KNOWN_HOSTS_PATH=""
fi

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
WORKDIR="$(mktemp -d -t virtual-pipe-organ-backup.XXXXXX)"
HB_TMP=""
cleanup() {
    rm -rf "${WORKDIR}"
    if [[ -n "${HB_TMP}" && -e "${HB_TMP}" ]]; then
        rm -f "${HB_TMP}"
    fi
}
trap cleanup EXIT

DUMP_FILE="${WORKDIR}/${POSTGRES_DB}-${TIMESTAMP}.dump"

# ------------------------------------------------------------------------------
# Step 1: Detect PostgreSQL mode & create custom-format dump
# ------------------------------------------------------------------------------
docker_db_running() {
    command -v docker >/dev/null 2>&1 || return 1
    [[ -f "${COMPOSE_FILE}" ]] || return 1
    docker compose -f "${COMPOSE_FILE}" ps --status running --services 2>/dev/null | grep -qx "${DB_SERVICE}"
}

if [[ "${DB_MODE}" == "auto" ]]; then
    if docker_db_running; then
        DB_MODE="docker"
    else
        DB_MODE="native"
    fi
fi

log "Starting PostgreSQL custom-format dump (mode=${DB_MODE}, db=${POSTGRES_DB}, append_only=${DB_BACKUP_APPEND_ONLY})..."

if [[ "${DB_MODE}" == "docker" ]]; then
    docker compose -f "${COMPOSE_FILE}" exec -T "${DB_SERVICE}" \
        pg_dump \
        --username="${POSTGRES_USER}" \
        --dbname="${POSTGRES_DB}" \
        --format=custom \
        --compress=6 \
        --no-owner \
        --no-acl \
        > "${DUMP_FILE}"
elif [[ "${DB_MODE}" == "native" ]]; then
    command -v pg_dump >/dev/null 2>&1 || die "pg_dump not found in PATH"
    if [[ -n "${DATABASE_URL:-}" && "${DATABASE_URL}" == postgres* ]]; then
        pg_dump \
            --dbname="${DATABASE_URL}" \
            --format=custom \
            --compress=6 \
            --no-owner \
            --no-acl \
            --file="${DUMP_FILE}"
    else
        pg_dump \
            --username="${POSTGRES_USER}" \
            --dbname="${POSTGRES_DB}" \
            --format=custom \
            --compress=6 \
            --no-owner \
            --no-acl \
            --file="${DUMP_FILE}"
    fi
else
    die "Unsupported DB_MODE: ${DB_MODE} (expected auto|docker|native)"
fi

[[ -s "${DUMP_FILE}" ]] || die "pg_dump produced an empty archive: ${DUMP_FILE}"
DUMP_SIZE="$(wc -c < "${DUMP_FILE}" | tr -d ' ')"
DUMP_SHA256="$(sha256sum "${DUMP_FILE}" | awk '{print $1}')"
log "Dump created: $(basename "${DUMP_FILE}") (${DUMP_SIZE} bytes, sha256=${DUMP_SHA256})."

# Verify custom-format dump TOC locally before pushing off-site
log "Verifying pg_dump archive integrity with pg_restore --list..."
if [[ "${DB_MODE}" == "docker" ]]; then
    docker compose -f "${COMPOSE_FILE}" exec -T "${DB_SERVICE}" \
        pg_restore --list < "${DUMP_FILE}" >/dev/null
else
    command -v pg_restore >/dev/null 2>&1 || die "pg_restore not found in PATH"
    pg_restore --list "${DUMP_FILE}" >/dev/null
fi
log "Local pg_restore archive verification passed."

# ------------------------------------------------------------------------------
# Step 2: Select off-site backup backend (borg -> restic -> sftp fallback)
# ------------------------------------------------------------------------------
if [[ "${BACKUP_TOOL}" == "auto" ]]; then
    if command -v borg >/dev/null 2>&1 && [[ -n "${BORG_REPO:-}" ]]; then
        BACKUP_TOOL="borg"
    elif command -v restic >/dev/null 2>&1 && [[ -n "${RESTIC_REPOSITORY:-}" ]]; then
        BACKUP_TOOL="restic"
    else
        BACKUP_TOOL="sftp"
    fi
fi

# ------------------------------------------------------------------------------
# Step 3A: BorgBackup (Append-Only Hetzner Storage Box Sub-Account)
# ------------------------------------------------------------------------------
# Designed for Hetzner Storage Box sub-accounts restricted via authorized_keys:
#   command="borg serve --restrict-to-path /home/uXXXXXX-sub1/borg-repo --append-only",restrict ssh-ed25519 ...
run_borg_backup() {
    command -v borg >/dev/null 2>&1 || die "borg is not installed"
    [[ -n "${BORG_REPO:-}" ]] || die "BORG_REPO is not set"
    if [[ -z "${BORG_PASSPHRASE:-}" && -z "${BORG_PASSCOMMAND:-}" && -z "${BORG_PASSPHRASE_FD:-}" ]]; then
        die "Set BORG_PASSPHRASE or BORG_PASSCOMMAND before running borg backups"
    fi

    if [[ -z "${BORG_RSH:-}" ]]; then
        local borg_ssh="ssh -p ${COLD_SFTP_PORT} -o BatchMode=yes"
        if [[ -n "${BACKUP_KNOWN_HOSTS_PATH}" ]]; then
            borg_ssh="${borg_ssh} -o StrictHostKeyChecking=yes -o UserKnownHostsFile=${BACKUP_KNOWN_HOSTS_PATH}"
        else
            log "WARNING: BACKUP_KNOWN_HOSTS_PATH is not set; falling back to StrictHostKeyChecking=accept-new (initial bootstrap only). Pin the Storage Box host key with ssh-keyscan for production."
            borg_ssh="${borg_ssh} -o StrictHostKeyChecking=accept-new"
        fi
        if [[ -n "${BACKUP_SSH_KEY_PATH}" && -f "${BACKUP_SSH_KEY_PATH}" ]]; then
            validate_safe_path "BACKUP_SSH_KEY_PATH" "${BACKUP_SSH_KEY_PATH}"
            borg_ssh="${borg_ssh} -i ${BACKUP_SSH_KEY_PATH}"
        fi
        export BORG_RSH="${borg_ssh}"
    fi

    log "Checking borg repository availability..."
    if ! borg info "${BORG_REPO}" >/dev/null 2>&1; then
        log "Initializing new borg repository at ${BORG_REPO}..."
        borg init --encryption=repokey-blake2 "${BORG_REPO}"
    fi

    # Keep a stable filename inside the archive so borg chunk deduplication works across runs
    local stable_dump="${WORKDIR}/${POSTGRES_DB}.dump"
    mv "${DUMP_FILE}" "${stable_dump}"

    local archive_name="${POSTGRES_DB}-${TIMESTAMP}"
    log "Uploading encrypted archive '${archive_name}' to borg repository..."
    borg create \
        --stats \
        --compression zstd,6 \
        "${BORG_REPO}::${archive_name}" \
        "${stable_dump}"

    if [[ "${DB_BACKUP_APPEND_ONLY}" == "true" ]]; then
        log "Append-only mode active (DB_BACKUP_APPEND_ONLY=true): skipping 'borg prune' and 'borg compact' on the production VM. Production VM credentials should be append-only (e.g. Hetzner Storage Box forced command 'borg serve --append-only'). Run deploy/scripts/prune_backups_admin.sh out-of-band from a separate admin workstation."
    else
        log "SECURITY WARNING: DB_BACKUP_APPEND_ONLY=false — running 'borg prune' and 'borg compact' from the production VM. A compromised VM with prune credentials can delete off-site backups! Prefer DB_BACKUP_APPEND_ONLY=true with out-of-band pruning via deploy/scripts/prune_backups_admin.sh."
        borg prune \
            --list \
            --glob-archives "${POSTGRES_DB}-*" \
            --keep-daily "${KEEP_DAILY}" \
            --keep-weekly "${KEEP_WEEKLY}" \
            --keep-monthly "${KEEP_MONTHLY}" \
            "${BORG_REPO}"
        borg compact "${BORG_REPO}"
    fi

    log "Verifying latest borg archive integrity (borg check --archives-only --last 1)..."
    borg check --archives-only --last 1 "${BORG_REPO}"

    log "Latest verified borg archives:"
    borg list --last 3 "${BORG_REPO}"
}

# ------------------------------------------------------------------------------
# Step 3B: Restic Encrypted Backup (rclone / sftp / s3 / rest)
# ------------------------------------------------------------------------------
run_restic_backup() {
    command -v restic >/dev/null 2>&1 || die "restic is not installed"
    [[ -n "${RESTIC_REPOSITORY:-}" ]] || die "RESTIC_REPOSITORY is not set"
    if [[ -z "${RESTIC_PASSWORD:-}" && -z "${RESTIC_PASSWORD_FILE:-}" ]]; then
        die "Set RESTIC_PASSWORD or RESTIC_PASSWORD_FILE before running restic backups"
    fi

    local -a restic_opts=()
    if [[ "${RESTIC_REPOSITORY}" == sftp:* ]]; then
        local ssh_args="-p ${COLD_SFTP_PORT} -o BatchMode=yes"
        if [[ -n "${BACKUP_KNOWN_HOSTS_PATH}" ]]; then
            ssh_args="${ssh_args} -o StrictHostKeyChecking=yes -o UserKnownHostsFile=${BACKUP_KNOWN_HOSTS_PATH}"
        else
            log "WARNING: BACKUP_KNOWN_HOSTS_PATH is not set; falling back to StrictHostKeyChecking=accept-new (initial bootstrap only). Pin the Storage Box host key with ssh-keyscan for production."
            ssh_args="${ssh_args} -o StrictHostKeyChecking=accept-new"
        fi
        if [[ -n "${BACKUP_SSH_KEY_PATH}" && -f "${BACKUP_SSH_KEY_PATH}" ]]; then
            validate_safe_path "BACKUP_SSH_KEY_PATH" "${BACKUP_SSH_KEY_PATH}"
            ssh_args="${ssh_args} -i ${BACKUP_SSH_KEY_PATH}"
        fi
        restic_opts+=(-o "sftp.args=${ssh_args}")
    elif [[ "${RESTIC_REPOSITORY}" == rclone:* ]]; then
        command -v rclone >/dev/null 2>&1 || die "rclone is required when RESTIC_REPOSITORY uses rclone:"
    fi

    log "Checking restic repository availability..."
    if ! restic "${restic_opts[@]}" snapshots --latest 1 >/dev/null 2>&1; then
        log "Initializing new restic repository at ${RESTIC_REPOSITORY}..."
        restic "${restic_opts[@]}" init
    fi

    # Keep a stable filename inside the snapshot so restic deduplication works across runs
    local stable_dump="${WORKDIR}/${POSTGRES_DB}.dump"
    mv "${DUMP_FILE}" "${stable_dump}"

    log "Uploading encrypted snapshot to restic repository..."
    restic "${restic_opts[@]}" backup \
        "${stable_dump}" \
        --tag "virtual-pipe-organ" \
        --tag "postgres" \
        --tag "db:${POSTGRES_DB}" \
        --host "${SITE_DOMAIN:-$(hostname -f 2>/dev/null || hostname)}"

    if [[ "${DB_BACKUP_APPEND_ONLY}" == "true" ]]; then
        log "Append-only mode active (DB_BACKUP_APPEND_ONLY=true): skipping 'restic forget --prune' on the production VM. Production VM credentials should be append-only/write-only (e.g. Hetzner Storage Box 'rclone serve restic --stdio --append-only' forced SSH command, Restic REST server '--append-only', or S3 Write-Only IAM + Object Lock). Run deploy/scripts/prune_backups_admin.sh out-of-band from a separate admin workstation."
    else
        log "SECURITY WARNING: DB_BACKUP_APPEND_ONLY=false — running 'restic forget --prune' from the production VM. A compromised VM with prune credentials can delete off-site backups! Prefer DB_BACKUP_APPEND_ONLY=true with out-of-band pruning via deploy/scripts/prune_backups_admin.sh."
        log "Applying retention policy (daily=${KEEP_DAILY}, weekly=${KEEP_WEEKLY}, monthly=${KEEP_MONTHLY})..."
        restic "${restic_opts[@]}" forget \
            --tag "postgres" \
            --prune \
            --keep-daily "${KEEP_DAILY}" \
            --keep-weekly "${KEEP_WEEKLY}" \
            --keep-monthly "${KEEP_MONTHLY}"
    fi

    log "Verifying repository metadata and data integrity (subset=${RESTIC_CHECK_SUBSET})..."
    restic "${restic_opts[@]}" check --read-data-subset="${RESTIC_CHECK_SUBSET}"

    log "Latest verified snapshots:"
    restic "${restic_opts[@]}" snapshots --tag "postgres" --latest 3
}

# ------------------------------------------------------------------------------
# Step 3C: SFTP Fallback (OpenSSL AES-256-CBC PBKDF2 + SHA-256 Verification)
# ------------------------------------------------------------------------------
# SECURITY NOTE: `borg` (--append-only) or `restic` (AEAD encryption + append-only
# REST/rclone/Object-Lock support) is strongly recommended over `openssl enc -aes-256-cbc`
# (unauthenticated CBC mode) for production backups. Use this SFTP fallback only
# when neither `borg` nor `restic` is available.
run_sftp_fallback() {
    command -v openssl >/dev/null 2>&1 || die "openssl is required for SFTP fallback encryption"
    command -v sftp >/dev/null 2>&1 || die "sftp client is required for SFTP fallback"
    [[ -n "${COLD_SFTP_HOST:-}" && -n "${COLD_SFTP_USERNAME:-}" ]] || \
        die "COLD_SFTP_HOST and COLD_SFTP_USERNAME must be set for SFTP backup"

    local pass="${BACKUP_ENCRYPTION_PASSPHRASE:-${RESTIC_PASSWORD:-}}"
    [[ -n "${pass}" ]] || die "Set BACKUP_ENCRYPTION_PASSPHRASE (or RESTIC_PASSWORD) for encrypted SFTP fallback"

    local remote_root="${COLD_SFTP_REMOTE_ROOT:-/virtual-pipe-organ-archive}"
    local enc_file="${DUMP_FILE}.enc"
    local sha_file="${enc_file}.sha256"
    local remote_dir="${remote_root}/db-backups"
    local remote_enc="${remote_dir}/$(basename "${enc_file}")"
    local remote_sha="${remote_dir}/$(basename "${sha_file}")"
    local verify_file="${WORKDIR}/verify.enc"

    validate_safe_path "COLD_SFTP_HOST" "${COLD_SFTP_HOST}"
    validate_safe_path "COLD_SFTP_USERNAME" "${COLD_SFTP_USERNAME}"
    validate_safe_path "COLD_SFTP_REMOTE_ROOT" "${remote_root}"
    validate_safe_path "remote_dir" "${remote_dir}"
    validate_safe_path "remote_enc" "${remote_enc}"
    validate_safe_path "remote_sha" "${remote_sha}"
    validate_safe_path "enc_file" "${enc_file}"
    validate_safe_path "sha_file" "${sha_file}"
    validate_safe_path "verify_file" "${verify_file}"

    # Note: Prefer `borg` or `restic` (AEAD-encrypted + append-only) in production.
    log "Encrypting dump with OpenSSL AES-256-CBC (PBKDF2)..."
    export BACKUP_ENC_PASS="${pass}"
    openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt \
        -in "${DUMP_FILE}" \
        -out "${enc_file}" \
        -pass env:BACKUP_ENC_PASS
    unset BACKUP_ENC_PASS

    local expected_sha
    expected_sha="$(sha256sum "${enc_file}" | awk '{print $1}')"
    printf '%s  %s\n' "${expected_sha}" "$(basename "${enc_file}")" > "${sha_file}"

    local -a sftp_opts=(-P "${COLD_SFTP_PORT}" -o BatchMode=yes)
    if [[ -n "${BACKUP_KNOWN_HOSTS_PATH}" ]]; then
        sftp_opts+=(-o StrictHostKeyChecking=yes -o "UserKnownHostsFile=${BACKUP_KNOWN_HOSTS_PATH}")
    else
        log "WARNING: BACKUP_KNOWN_HOSTS_PATH is not set; falling back to StrictHostKeyChecking=accept-new (initial bootstrap only). Pin the Storage Box host key with ssh-keyscan for production."
        sftp_opts+=(-o StrictHostKeyChecking=accept-new)
    fi
    if [[ -n "${BACKUP_SSH_KEY_PATH}" && -f "${BACKUP_SSH_KEY_PATH}" ]]; then
        validate_safe_path "BACKUP_SSH_KEY_PATH" "${BACKUP_SSH_KEY_PATH}"
        sftp_opts+=(-i "${BACKUP_SSH_KEY_PATH}")
    fi

    log "Uploading encrypted dump to sftp://${COLD_SFTP_USERNAME}@${COLD_SFTP_HOST}:${COLD_SFTP_PORT}${remote_dir}..."
    local batch_up="${WORKDIR}/sftp_upload.batch"
    cat > "${batch_up}" <<EOF
-mkdir "${remote_root}"
-mkdir "${remote_dir}"
put "${enc_file}" "${remote_enc}.part"
rename "${remote_enc}.part" "${remote_enc}"
put "${sha_file}" "${remote_sha}"
EOF
    sftp "${sftp_opts[@]}" -b "${batch_up}" "${COLD_SFTP_USERNAME}@${COLD_SFTP_HOST}"

    # Re-download and verify SHA-256 end-to-end
    log "Verifying uploaded encrypted archive by read-back SHA-256..."
    local batch_dl="${WORKDIR}/sftp_verify.batch"
    cat > "${batch_dl}" <<EOF
get "${remote_enc}" "${verify_file}"
EOF
    sftp "${sftp_opts[@]}" -b "${batch_dl}" "${COLD_SFTP_USERNAME}@${COLD_SFTP_HOST}" >/dev/null
    local actual_sha
    actual_sha="$(sha256sum "${verify_file}" | awk '{print $1}')"
    [[ "${actual_sha}" == "${expected_sha}" ]] || \
        die "SHA-256 mismatch after Storage Box upload! expected=${expected_sha} actual=${actual_sha}"

    log "SFTP fallback backup verified (SHA-256: ${actual_sha})."
    log "Note: For delete-isolated append-only backups, configure 'borg' (BORG_REPO) or 'restic' (RESTIC_REPOSITORY)."
}

# ------------------------------------------------------------------------------
# Step 4: Write Verified Backup Heartbeat JSON (Atomic, chmod 644)
# ------------------------------------------------------------------------------
write_backup_heartbeat() {
    [[ -n "${DB_BACKUP_HEARTBEAT_PATH}" ]] || return 0
    local hb_dir
    hb_dir="$(dirname "${DB_BACKUP_HEARTBEAT_PATH}")"
    if [[ -L "${hb_dir}" ]]; then
        die "Refusing to write heartbeat into symlink directory: '${hb_dir}'"
    fi
    if [[ -L "${DB_BACKUP_HEARTBEAT_PATH}" ]]; then
        die "Refusing to overwrite symlink heartbeat target: '${DB_BACKUP_HEARTBEAT_PATH}'"
    fi
    if ! mkdir -p "${hb_dir}" 2>/dev/null; then
        log "WARNING: Could not create heartbeat directory '${hb_dir}'; skipping heartbeat write."
        return 0
    fi
    if [[ -L "${hb_dir}" ]]; then
        die "Refusing to write heartbeat into symlink directory: '${hb_dir}'"
    fi
    if [[ ! -w "${hb_dir}" ]]; then
        log "WARNING: Heartbeat directory '${hb_dir}' is not writable; skipping heartbeat write."
        return 0
    fi

    local hb_ts
    HB_TMP="$(mktemp "${hb_dir}/.db_backup_heartbeat.XXXXXX")"
    hb_ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    cat > "${HB_TMP}" <<EOF
{
  "status": "ok",
  "timestamp_utc": "${hb_ts}",
  "database": "${POSTGRES_DB}",
  "backup_tool": "${BACKUP_TOOL}",
  "append_only": ${DB_BACKUP_APPEND_ONLY},
  "dump_size_bytes": ${DUMP_SIZE},
  "dump_sha256": "${DUMP_SHA256}"
}
EOF
    chmod 644 "${HB_TMP}"
    if [[ -L "${DB_BACKUP_HEARTBEAT_PATH}" ]]; then
        die "Refusing to overwrite symlink heartbeat target: '${DB_BACKUP_HEARTBEAT_PATH}'"
    fi
    mv -f "${HB_TMP}" "${DB_BACKUP_HEARTBEAT_PATH}"
    HB_TMP=""
    log "Verified backup heartbeat written to ${DB_BACKUP_HEARTBEAT_PATH}."
}

case "${BACKUP_TOOL}" in
    borg)
        run_borg_backup
        ;;
    restic)
        run_restic_backup
        ;;
    sftp)
        run_sftp_fallback
        ;;
    *)
        die "Unsupported BACKUP_TOOL: ${BACKUP_TOOL} (expected auto|borg|restic|sftp)"
        ;;
esac

write_backup_heartbeat
log "Database backup completed and verified successfully."
