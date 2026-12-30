#!/usr/bin/env bash
# ==============================================================================
# Virtual Pipe Organ — Safe PostgreSQL Restore from Hetzner Storage Box
# ==============================================================================
# Restores a custom-format PostgreSQL dump from either:
#   1. A `restic` snapshot on Hetzner Storage Box / S3 (`--snapshot latest|<id>`)
#   2. A local `.dump` or OpenSSL-encrypted `.dump.enc` file (`--file <path>`)
#
# Safety Guardrails:
#   - Verifies archive TOC with `pg_restore --list` BEFORE touching PostgreSQL
#   - Supports `--target-db <scratch_db>` for non-destructive DR restore drills
#   - Supports `--dry-run` to fetch and validate without modifying any database
#   - Requires interactive confirmation unless `--yes` is explicitly supplied
#   - Automatically ensures `pg_trgm` and `unaccent` extensions on target DB
#
# Environment variables (loaded from ENV_FILE or repo `.env`):
#   POSTGRES_DB / POSTGRES_USER   PostgreSQL DB/user identifiers
#   RESTIC_REPOSITORY / PASSWORD  Restic repo & passphrase
#   BACKUP_SSH_KEY_PATH           SSH private key for Storage Box
#   BACKUP_KNOWN_HOSTS_PATH       Pinned SSH known_hosts file (recommended for StrictHostKeyChecking=yes)
#
# Examples:
#   # 1. List available snapshots:
#   ./deploy/scripts/restore_db.sh --list
#
#   # 2. Non-destructive disaster-recovery test into a fresh scratch database:
#   ./deploy/scripts/restore_db.sh --snapshot latest --target-db virtual_pipe_organ_dr_test --create-db
#
#   # 3. Full production restore (stop web & worker containers first!):
#   ./deploy/scripts/restore_db.sh --snapshot latest --clean
#
#   # 4. Restore from an encrypted SFTP fallback file:
#   ./deploy/scripts/restore_db.sh --file ./virtual-pipe-organ-20260101T031500Z.dump.enc --target-db virtual_pipe_organ_dr_test --create-db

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
    printf '[%s] [restore] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

die() {
    printf '[%s] [restore] ERROR: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Usage: restore_db.sh [OPTIONS]

Options:
  --list                  List available restic PostgreSQL snapshots and exit
  --snapshot <id|latest>  Restic snapshot ID to restore (default: latest)
  --file <path>           Restore from a local .dump or .dump.enc file instead of restic
  --target-db <name>      Target PostgreSQL database name (default: POSTGRES_DB from .env)
  --create-db             Create target database if it does not exist (ideal for DR drills)
  --clean                 Drop existing objects before recreating (--clean --if-exists)
  --dry-run               Fetch and verify dump with pg_restore --list only; make no DB changes
  --yes                   Skip interactive confirmation prompt
  -h, --help              Show this help message
EOF
}

load_env_file() {
    local file="$1"
    [[ -f "${file}" ]] || return 0
    while IFS= read -r line || [[ -n "${line}" ]]; do
        line="${line%$'\r'}"
        [[ -z "${line}" || "${line}" =~ ^[[:space:]]*# ]] && continue
        if [[ "${line}" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            local key="${BASH_REMATCH[1]}"
            local val="${BASH_REMATCH[2]}"
            if [[ "${val}" =~ ^\"(.*)\"$ ]]; then
                val="${BASH_REMATCH[1]}"
            elif [[ "${val}" =~ ^\'(.*)\'$ ]]; then
                val="${BASH_REMATCH[1]}"
            fi
            if [[ -z "${!key+x}" ]]; then
                export "${key}=${val}"
            fi
        fi
    done < "${file}"
}

if [[ -n "${ENV_FILE}" && -f "${ENV_FILE}" ]]; then
    load_env_file "${ENV_FILE}"
fi

# Parse CLI flags
LIST_ONLY=false
SNAPSHOT_ID="latest"
LOCAL_FILE=""
TARGET_DB=""
CREATE_DB=false
CLEAN_OBJECTS=false
DRY_RUN=false
ASSUME_YES=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --list)
            LIST_ONLY=true
            shift
            ;;
        --snapshot)
            [[ $# -ge 2 ]] || die "--snapshot requires a value"
            SNAPSHOT_ID="$2"
            shift 2
            ;;
        --file)
            [[ $# -ge 2 ]] || die "--file requires a path"
            LOCAL_FILE="$2"
            shift 2
            ;;
        --target-db)
            [[ $# -ge 2 ]] || die "--target-db requires a database name"
            TARGET_DB="$2"
            shift 2
            ;;
        --create-db)
            CREATE_DB=true
            shift
            ;;
        --clean)
            CLEAN_OBJECTS=true
            shift
            ;;
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        --yes)
            ASSUME_YES=true
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1 (use --help for usage)"
            ;;
    esac
done

DB_MODE="${DB_MODE:-auto}"
COMPOSE_FILE="${COMPOSE_FILE:-${REPO_ROOT}/deploy/docker-compose.prod.yml}"
DB_SERVICE="${DB_SERVICE:-db}"
POSTGRES_DB="${POSTGRES_DB:-virtual_pipe_organ}"
POSTGRES_USER="${POSTGRES_USER:-virtual_pipe_organ}"
COLD_SFTP_PORT="${COLD_SFTP_PORT:-23}"
BACKUP_SSH_KEY_PATH="${BACKUP_SSH_KEY_PATH:-${COLD_SFTP_PRIVATE_KEY_PATH:-}}"
TARGET_DB="${TARGET_DB:-${POSTGRES_DB}}"

# Validate PostgreSQL identifiers to prevent SQL injection in CREATE DATABASE / psql calls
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
    if [[ "${val}" =~ [[:space:]] || "${val}" == *\"* || "${val}" == *\'* ]]; then
        die "Invalid ${label}: must not contain whitespace, newlines, or quotes"
    fi
}

validate_pg_ident "POSTGRES_DB" "${POSTGRES_DB}"
validate_pg_ident "POSTGRES_USER" "${POSTGRES_USER}"
validate_pg_ident "TARGET_DB" "${TARGET_DB}"
[[ "${COLD_SFTP_PORT}" =~ ^[0-9]+$ ]] || die "Invalid COLD_SFTP_PORT: '${COLD_SFTP_PORT}'"
validate_safe_path "BACKUP_SSH_KEY_PATH" "${BACKUP_SSH_KEY_PATH}"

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

restic_opts=()
build_restic_opts() {
    command -v restic >/dev/null 2>&1 || die "restic is not installed"
    [[ -n "${RESTIC_REPOSITORY:-}" ]] || die "RESTIC_REPOSITORY is not set"
    if [[ -z "${RESTIC_PASSWORD:-}" && -z "${RESTIC_PASSWORD_FILE:-}" ]]; then
        die "Set RESTIC_PASSWORD or RESTIC_PASSWORD_FILE to read restic snapshots"
    fi
    restic_opts=()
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
    fi
}

if [[ "${LIST_ONLY}" == "true" ]]; then
    build_restic_opts
    restic "${restic_opts[@]}" snapshots --tag "postgres"
    exit 0
fi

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

WORKDIR="$(mktemp -d -t virtual-pipe-organ-restore.XXXXXX)"
trap 'rm -rf "${WORKDIR}"' EXIT

DUMP_FILE="${WORKDIR}/restore.dump"

# ------------------------------------------------------------------------------
# Step 1: Retrieve dump from restic or local/encrypted file
# ------------------------------------------------------------------------------
if [[ -n "${LOCAL_FILE}" ]]; then
    [[ -f "${LOCAL_FILE}" ]] || die "Local backup file not found: ${LOCAL_FILE}"
    if [[ "${LOCAL_FILE}" == *.enc ]]; then
        # Note: `restic` (AEAD-encrypted) is strongly recommended over `openssl enc -aes-256-cbc`
        # for production backups; this branch supports decrypting legacy/fallback `.dump.enc` files.
        command -v openssl >/dev/null 2>&1 || die "openssl is required to decrypt ${LOCAL_FILE}"
        local_pass="${BACKUP_ENCRYPTION_PASSPHRASE:-${RESTIC_PASSWORD:-}}"
        [[ -n "${local_pass}" ]] || die "Set BACKUP_ENCRYPTION_PASSPHRASE (or RESTIC_PASSWORD) to decrypt ${LOCAL_FILE}"
        log "Decrypting ${LOCAL_FILE}..."
        export BACKUP_ENC_PASS="${local_pass}"
        openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 \
            -in "${LOCAL_FILE}" \
            -out "${DUMP_FILE}" \
            -pass env:BACKUP_ENC_PASS
        unset BACKUP_ENC_PASS
    else
        cp "${LOCAL_FILE}" "${DUMP_FILE}"
    fi
else
    build_restic_opts
    log "Fetching snapshot '${SNAPSHOT_ID}' from ${RESTIC_REPOSITORY}..."
    RESTORE_STAGE="${WORKDIR}/restic_out"
    mkdir -p "${RESTORE_STAGE}"
    restic "${restic_opts[@]}" restore "${SNAPSHOT_ID}" --tag "postgres" --target "${RESTORE_STAGE}"

    FOUND_DUMP="$(find "${RESTORE_STAGE}" -type f -name '*.dump' | head -n 1 || true)"
    [[ -n "${FOUND_DUMP}" && -s "${FOUND_DUMP}" ]] || \
        die "No .dump file found inside restic snapshot '${SNAPSHOT_ID}'"
    cp "${FOUND_DUMP}" "${DUMP_FILE}"
fi

# ------------------------------------------------------------------------------
# Step 2: Verify dump archive integrity BEFORE touching any database
# ------------------------------------------------------------------------------
log "Verifying backup archive with pg_restore --list..."
if [[ "${DB_MODE}" == "docker" ]]; then
    TOC_LINES="$(docker compose -f "${COMPOSE_FILE}" exec -T "${DB_SERVICE}" \
        pg_restore --list < "${DUMP_FILE}" | wc -l | tr -d ' ')"
else
    command -v pg_restore >/dev/null 2>&1 || die "pg_restore not found in PATH"
    TOC_LINES="$(pg_restore --list "${DUMP_FILE}" | wc -l | tr -d ' ')"
fi
log "Archive verified successfully (${TOC_LINES} TOC entries)."

if [[ "${DRY_RUN}" == "true" ]]; then
    log "Dry-run complete. No database changes were made."
    exit 0
fi

# ------------------------------------------------------------------------------
# Step 3: Interactive safety confirmation
# ------------------------------------------------------------------------------
if [[ "${ASSUME_YES}" != "true" ]]; then
    printf '\n'
    printf 'WARNING: About to restore into PostgreSQL database "%s" (mode=%s, clean=%s).\n' \
        "${TARGET_DB}" "${DB_MODE}" "${CLEAN_OBJECTS}"
    if [[ "${TARGET_DB}" == "${POSTGRES_DB}" ]]; then
        printf 'TIP: Stop web and worker services before restoring the live production database.\n'
    fi
    printf 'Type "%s" to continue: ' "${TARGET_DB}"
    read -r confirm
    [[ "${confirm}" == "${TARGET_DB}" ]] || die "Confirmation did not match. Aborting."
fi

# ------------------------------------------------------------------------------
# Step 4: Prepare target database & required extensions (pg_trgm, unaccent)
# ------------------------------------------------------------------------------
run_psql() {
    local db="$1"
    local sql="$2"
    if [[ "${DB_MODE}" == "docker" ]]; then
        docker compose -f "${COMPOSE_FILE}" exec -T "${DB_SERVICE}" \
            psql --username="${POSTGRES_USER}" --dbname="${db}" --set ON_ERROR_STOP=1 --command="${sql}"
    else
        psql --username="${POSTGRES_USER}" --dbname="${db}" --set ON_ERROR_STOP=1 --command="${sql}"
    fi
}

if [[ "${CREATE_DB}" == "true" ]]; then
    log "Ensuring target database '${TARGET_DB}' exists..."
    EXISTS="$(run_psql postgres "SELECT 1 FROM pg_database WHERE datname = '${TARGET_DB}';" | grep -c '^ *1$' || true)"
    if [[ "${EXISTS}" -eq 0 ]]; then
        run_psql postgres "CREATE DATABASE \"${TARGET_DB}\" OWNER \"${POSTGRES_USER}\";"
    fi
fi

log "Ensuring pg_trgm and unaccent extensions exist in '${TARGET_DB}'..."
run_psql "${TARGET_DB}" "CREATE EXTENSION IF NOT EXISTS pg_trgm; CREATE EXTENSION IF NOT EXISTS unaccent;"

# ------------------------------------------------------------------------------
# Step 5: Execute transactional pg_restore
# ------------------------------------------------------------------------------
restore_flags=(
    --no-owner
    --no-acl
    --single-transaction
    --exit-on-error
)
if [[ "${CLEAN_OBJECTS}" == "true" ]]; then
    restore_flags+=(--clean --if-exists)
fi

log "Restoring archive into '${TARGET_DB}'..."
if [[ "${DB_MODE}" == "docker" ]]; then
    docker compose -f "${COMPOSE_FILE}" exec -T "${DB_SERVICE}" \
        pg_restore \
        --username="${POSTGRES_USER}" \
        --dbname="${TARGET_DB}" \
        "${restore_flags[@]}" \
        < "${DUMP_FILE}"
else
    pg_restore \
        --username="${POSTGRES_USER}" \
        --dbname="${TARGET_DB}" \
        "${restore_flags[@]}" \
        "${DUMP_FILE}"
fi

log "Restore into '${TARGET_DB}' succeeded."
log "Next step: run 'python manage.py check' and verify row counts before restarting web & worker."
