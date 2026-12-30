#!/usr/bin/env bash
# ==============================================================================
# Virtual Pipe Organ — Out-of-Band Admin Backup Pruning & Compaction
# ==============================================================================
#
#  ############################################################################
#  # WARNING: RUN ONLY FROM A SEPARATE ADMIN WORKSTATION                      #
#  # NEVER INSTALL THE ADMIN PRUNE KEY OR UNRESTRICTED CREDENTIALS ON THE     #
#  # PRODUCTION VM!                                                           #
#  ############################################################################
#
# Why this script is separate from `backup_db_to_storagebox.sh`:
#   The production VM runs with append-only / write-only backup credentials
#   (`DB_BACKUP_APPEND_ONLY=true`) so that even full root compromise of the
#   production VM cannot delete or overwrite historical database backups.
#   Run this script periodically (e.g., weekly/monthly) from a trusted admin
#   workstation holding unrestricted admin credentials to apply retention
#   policies, reclaim space, and verify repository integrity.
#
# Supported backends:
#   - `restic`: runs `restic forget --prune` + `restic check`
#   - `borg`:   runs `borg prune` + `borg compact` + `borg check`
#
# Environment variables (loaded from ENV_FILE if provided, or passed in env):
#   BACKUP_TOOL                   auto (default) | borg | restic
#   POSTGRES_DB                   Archive prefix for borg (default: virtual_pipe_organ)
#   KEEP_DAILY                    Default: 7
#   KEEP_WEEKLY                   Default: 4
#   KEEP_MONTHLY                  Default: 12
#   COLD_SFTP_PORT                Default: 23
#   ADMIN_BACKUP_SSH_KEY_PATH     Unrestricted admin SSH private key (OFF-VM ONLY!)
#   ADMIN_BACKUP_KNOWN_HOSTS_PATH Pinned Storage Box known_hosts file
#   ADMIN_BORG_REPO               Borg repo URL (falls back to BORG_REPO)
#   ADMIN_BORG_PASSPHRASE         Borg passphrase (falls back to BORG_PASSPHRASE)
#   ADMIN_RESTIC_REPOSITORY       Restic repo URL (falls back to RESTIC_REPOSITORY)
#   ADMIN_RESTIC_PASSWORD         Restic password (falls back to RESTIC_PASSWORD)
#   ADMIN_AWS_ACCESS_KEY_ID       Unrestricted S3 admin key (optional, for S3 restic)
#   ADMIN_AWS_SECRET_ACCESS_KEY   Unrestricted S3 admin secret (optional, for S3 restic)
#   RESTIC_CHECK_SUBSET           Default: 10% (set 100% for full audit)
#
# Usage:
#   ADMIN_BACKUP_SSH_KEY_PATH=~/.ssh/storagebox_admin_id_ed25519 \
#     ADMIN_BORG_REPO="ssh://uXXXXXX-sub1@uXXXXXX.your-storagebox.de:23/./borg-repo" \
#     BORG_PASSPHRASE="..." \
#     ./deploy/scripts/prune_backups_admin.sh
#
#   ./deploy/scripts/prune_backups_admin.sh --tool restic --dry-run

set -euo pipefail
umask 077

log() {
    printf '[%s] [admin-prune] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

die() {
    printf '[%s] [admin-prune] ERROR: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Usage: prune_backups_admin.sh [OPTIONS]

RUN ONLY FROM A SEPARATE ADMIN WORKSTATION — NEVER INSTALL THE ADMIN PRUNE KEY
ON THE PRODUCTION VM.

Options:
  --tool <auto|borg|restic>  Backup tool to prune (default: auto)
  --env-file <path>          Optional admin-only env file to load
  --keep-daily <N>           Daily backups to keep (default: 7)
  --keep-weekly <N>          Weekly backups to keep (default: 4)
  --keep-monthly <N>         Monthly backups to keep (default: 12)
  --dry-run                  Preview what would be pruned without deleting anything
  -h, --help                 Show this help message
EOF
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
    [[ -f "${file}" ]] || die "Env file not found: ${file}"
    check_env_file_permissions "${file}"
    while IFS= read -r line || [[ -n "${line}" ]]; do
        line="${line%$'\r'}"
        [[ -z "${line}" || "${line}" =~ ^[[:space:]]*# ]] && continue
        if [[ "${line}" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            local key="${BASH_REMATCH[1]}"
            local val="${BASH_REMATCH[2]}"
            # Allowlist only Virtual Pipe Organ admin-prune variables (never PATH, LD_PRELOAD, BASH_ENV, BORG_RSH, BORG_PASSCOMMAND, etc.)
            case "${key}" in
                BACKUP_TOOL|POSTGRES_DB|COLD_SFTP_PORT|\
                KEEP_DAILY|KEEP_WEEKLY|KEEP_MONTHLY|RESTIC_CHECK_SUBSET|\
                BACKUP_KNOWN_HOSTS_PATH|ADMIN_BACKUP_SSH_KEY_PATH|ADMIN_BACKUP_KNOWN_HOSTS_PATH|\
                ADMIN_BORG_REPO|ADMIN_BORG_PASSPHRASE|BORG_REPO|BORG_PASSPHRASE|\
                ADMIN_RESTIC_REPOSITORY|ADMIN_RESTIC_PASSWORD|ADMIN_RESTIC_PASSWORD_FILE|\
                RESTIC_REPOSITORY|RESTIC_PASSWORD|RESTIC_PASSWORD_FILE|\
                ADMIN_AWS_ACCESS_KEY_ID|ADMIN_AWS_SECRET_ACCESS_KEY|\
                AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_DEFAULT_REGION|RCLONE_CONFIG)
                    ;;
                *)
                    continue
                    ;;
            esac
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

ENV_FILE="${ENV_FILE:-}"
CLI_TOOL=""
CLI_KEEP_DAILY=""
CLI_KEEP_WEEKLY=""
CLI_KEEP_MONTHLY=""
DRY_RUN=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --tool)
            [[ $# -ge 2 ]] || die "--tool requires a value (auto|borg|restic)"
            CLI_TOOL="$2"
            shift 2
            ;;
        --env-file)
            [[ $# -ge 2 ]] || die "--env-file requires a path"
            ENV_FILE="$2"
            shift 2
            ;;
        --keep-daily)
            [[ $# -ge 2 ]] || die "--keep-daily requires a number"
            CLI_KEEP_DAILY="$2"
            shift 2
            ;;
        --keep-weekly)
            [[ $# -ge 2 ]] || die "--keep-weekly requires a number"
            CLI_KEEP_WEEKLY="$2"
            shift 2
            ;;
        --keep-monthly)
            [[ $# -ge 2 ]] || die "--keep-monthly requires a number"
            CLI_KEEP_MONTHLY="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=true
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

if [[ -n "${ENV_FILE}" ]]; then
    load_env_file "${ENV_FILE}"
fi

BACKUP_TOOL="${CLI_TOOL:-${BACKUP_TOOL:-auto}}"
POSTGRES_DB="${POSTGRES_DB:-virtual_pipe_organ}"
COLD_SFTP_PORT="${COLD_SFTP_PORT:-23}"
KEEP_DAILY="${CLI_KEEP_DAILY:-${KEEP_DAILY:-7}}"
KEEP_WEEKLY="${CLI_KEEP_WEEKLY:-${KEEP_WEEKLY:-4}}"
KEEP_MONTHLY="${CLI_KEEP_MONTHLY:-${KEEP_MONTHLY:-12}}"
RESTIC_CHECK_SUBSET="${RESTIC_CHECK_SUBSET:-10%}"

ADMIN_BACKUP_SSH_KEY_PATH="${ADMIN_BACKUP_SSH_KEY_PATH:-}"
ADMIN_BACKUP_KNOWN_HOSTS_PATH="${ADMIN_BACKUP_KNOWN_HOSTS_PATH:-${BACKUP_KNOWN_HOSTS_PATH:-}}"
ADMIN_BORG_REPO="${ADMIN_BORG_REPO:-${BORG_REPO:-}}"
ADMIN_RESTIC_REPOSITORY="${ADMIN_RESTIC_REPOSITORY:-${RESTIC_REPOSITORY:-}}"

if [[ -n "${ADMIN_BORG_PASSPHRASE:-}" ]]; then
    export BORG_PASSPHRASE="${ADMIN_BORG_PASSPHRASE}"
fi
if [[ -n "${ADMIN_RESTIC_PASSWORD:-}" ]]; then
    export RESTIC_PASSWORD="${ADMIN_RESTIC_PASSWORD}"
fi
if [[ -n "${ADMIN_RESTIC_PASSWORD_FILE:-}" ]]; then
    export RESTIC_PASSWORD_FILE="${ADMIN_RESTIC_PASSWORD_FILE}"
fi
if [[ -n "${ADMIN_AWS_ACCESS_KEY_ID:-}" ]]; then
    export AWS_ACCESS_KEY_ID="${ADMIN_AWS_ACCESS_KEY_ID}"
fi
if [[ -n "${ADMIN_AWS_SECRET_ACCESS_KEY:-}" ]]; then
    export AWS_SECRET_ACCESS_KEY="${ADMIN_AWS_SECRET_ACCESS_KEY}"
fi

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
[[ "${COLD_SFTP_PORT}" =~ ^[0-9]+$ ]] || die "Invalid COLD_SFTP_PORT: '${COLD_SFTP_PORT}'"
[[ "${KEEP_DAILY}" =~ ^[0-9]+$ ]] || die "Invalid KEEP_DAILY: '${KEEP_DAILY}'"
[[ "${KEEP_WEEKLY}" =~ ^[0-9]+$ ]] || die "Invalid KEEP_WEEKLY: '${KEEP_WEEKLY}'"
[[ "${KEEP_MONTHLY}" =~ ^[0-9]+$ ]] || die "Invalid KEEP_MONTHLY: '${KEEP_MONTHLY}'"
validate_safe_path "ADMIN_BACKUP_SSH_KEY_PATH" "${ADMIN_BACKUP_SSH_KEY_PATH}"
validate_safe_path "ADMIN_BACKUP_KNOWN_HOSTS_PATH" "${ADMIN_BACKUP_KNOWN_HOSTS_PATH}"

if [[ -n "${ADMIN_BACKUP_KNOWN_HOSTS_PATH}" && ! -f "${ADMIN_BACKUP_KNOWN_HOSTS_PATH}" ]]; then
    die "Pinned known_hosts file not found: ${ADMIN_BACKUP_KNOWN_HOSTS_PATH}"
fi

if [[ "${BACKUP_TOOL}" == "auto" ]]; then
    if command -v borg >/dev/null 2>&1 && [[ -n "${ADMIN_BORG_REPO}" ]]; then
        BACKUP_TOOL="borg"
    elif command -v restic >/dev/null 2>&1 && [[ -n "${ADMIN_RESTIC_REPOSITORY}" ]]; then
        BACKUP_TOOL="restic"
    else
        die "Could not auto-detect backup tool. Set ADMIN_BORG_REPO or ADMIN_RESTIC_REPOSITORY (or pass --tool borg|restic)."
    fi
fi

log "Starting out-of-band admin prune (tool=${BACKUP_TOOL}, dry_run=${DRY_RUN}, daily=${KEEP_DAILY}, weekly=${KEEP_WEEKLY}, monthly=${KEEP_MONTHLY})..."
log "Reminder: Verify you are running this from a separate admin workstation, NEVER on the production VM."

prune_borg() {
    command -v borg >/dev/null 2>&1 || die "borg is not installed"
    [[ -n "${ADMIN_BORG_REPO}" ]] || die "ADMIN_BORG_REPO (or BORG_REPO) is not set"
    if [[ -z "${BORG_PASSPHRASE:-}" && -z "${BORG_PASSCOMMAND:-}" && -z "${BORG_PASSPHRASE_FD:-}" ]]; then
        die "Set ADMIN_BORG_PASSPHRASE / BORG_PASSPHRASE or BORG_PASSCOMMAND"
    fi

    if [[ -z "${BORG_RSH:-}" ]]; then
        local borg_ssh="ssh -p ${COLD_SFTP_PORT} -o BatchMode=yes"
        if [[ -n "${ADMIN_BACKUP_KNOWN_HOSTS_PATH}" ]]; then
            borg_ssh="${borg_ssh} -o StrictHostKeyChecking=yes -o UserKnownHostsFile=${ADMIN_BACKUP_KNOWN_HOSTS_PATH}"
        else
            log "WARNING: ADMIN_BACKUP_KNOWN_HOSTS_PATH is not set; using StrictHostKeyChecking=accept-new."
            borg_ssh="${borg_ssh} -o StrictHostKeyChecking=accept-new"
        fi
        if [[ -n "${ADMIN_BACKUP_SSH_KEY_PATH}" ]]; then
            [[ -f "${ADMIN_BACKUP_SSH_KEY_PATH}" ]] || die "ADMIN_BACKUP_SSH_KEY_PATH not found: ${ADMIN_BACKUP_SSH_KEY_PATH}"
            borg_ssh="${borg_ssh} -i ${ADMIN_BACKUP_SSH_KEY_PATH}"
        else
            die "Set ADMIN_BACKUP_SSH_KEY_PATH to your unrestricted off-VM admin SSH key (never reuse the VM's append-only key)."
        fi
        export BORG_RSH="${borg_ssh}"
    fi

    local -a prune_args=(
        --list
        --stats
        --glob-archives "${POSTGRES_DB}-*"
        --keep-daily "${KEEP_DAILY}"
        --keep-weekly "${KEEP_WEEKLY}"
        --keep-monthly "${KEEP_MONTHLY}"
    )
    if [[ "${DRY_RUN}" == "true" ]]; then
        prune_args+=(--dry-run)
    fi

    log "Running borg prune on ${ADMIN_BORG_REPO}..."
    borg prune "${prune_args[@]}" "${ADMIN_BORG_REPO}"

    if [[ "${DRY_RUN}" == "true" ]]; then
        log "Dry-run complete; skipping 'borg compact' and 'borg check'."
        return 0
    fi

    log "Compacting freed segments (borg compact)..."
    borg compact "${ADMIN_BORG_REPO}"

    log "Verifying full borg repository integrity (borg check)..."
    borg check "${ADMIN_BORG_REPO}"
}

prune_restic() {
    command -v restic >/dev/null 2>&1 || die "restic is not installed"
    [[ -n "${ADMIN_RESTIC_REPOSITORY}" ]] || die "ADMIN_RESTIC_REPOSITORY (or RESTIC_REPOSITORY) is not set"
    if [[ -z "${RESTIC_PASSWORD:-}" && -z "${RESTIC_PASSWORD_FILE:-}" ]]; then
        die "Set ADMIN_RESTIC_PASSWORD / RESTIC_PASSWORD or RESTIC_PASSWORD_FILE"
    fi

    export RESTIC_REPOSITORY="${ADMIN_RESTIC_REPOSITORY}"

    local -a restic_opts=()
    if [[ "${RESTIC_REPOSITORY}" == sftp:* ]]; then
        local ssh_args="-p ${COLD_SFTP_PORT} -o BatchMode=yes"
        if [[ -n "${ADMIN_BACKUP_KNOWN_HOSTS_PATH}" ]]; then
            ssh_args="${ssh_args} -o StrictHostKeyChecking=yes -o UserKnownHostsFile=${ADMIN_BACKUP_KNOWN_HOSTS_PATH}"
        else
            log "WARNING: ADMIN_BACKUP_KNOWN_HOSTS_PATH is not set; using StrictHostKeyChecking=accept-new."
            ssh_args="${ssh_args} -o StrictHostKeyChecking=accept-new"
        fi
        if [[ -n "${ADMIN_BACKUP_SSH_KEY_PATH}" ]]; then
            [[ -f "${ADMIN_BACKUP_SSH_KEY_PATH}" ]] || die "ADMIN_BACKUP_SSH_KEY_PATH not found: ${ADMIN_BACKUP_SSH_KEY_PATH}"
            ssh_args="${ssh_args} -i ${ADMIN_BACKUP_SSH_KEY_PATH}"
        else
            die "Set ADMIN_BACKUP_SSH_KEY_PATH to your unrestricted off-VM admin SSH key for sftp: restic pruning."
        fi
        restic_opts+=(-o "sftp.args=${ssh_args}")
    elif [[ "${RESTIC_REPOSITORY}" == rclone:* ]]; then
        command -v rclone >/dev/null 2>&1 || die "rclone is required when RESTIC_REPOSITORY uses rclone:"
    fi

    local -a forget_args=(
        --tag "postgres"
        --prune
        --keep-daily "${KEEP_DAILY}"
        --keep-weekly "${KEEP_WEEKLY}"
        --keep-monthly "${KEEP_MONTHLY}"
    )
    if [[ "${DRY_RUN}" == "true" ]]; then
        forget_args+=(--dry-run)
    fi

    log "Running restic forget --prune on ${RESTIC_REPOSITORY}..."
    restic "${restic_opts[@]}" forget "${forget_args[@]}"

    if [[ "${DRY_RUN}" == "true" ]]; then
        log "Dry-run complete; skipping 'restic check'."
        return 0
    fi

    log "Verifying repository metadata and data integrity (subset=${RESTIC_CHECK_SUBSET})..."
    restic "${restic_opts[@]}" check --read-data-subset="${RESTIC_CHECK_SUBSET}"
}

case "${BACKUP_TOOL}" in
    borg)
        prune_borg
        ;;
    restic)
        prune_restic
        ;;
    *)
        die "Unsupported BACKUP_TOOL for admin pruning: ${BACKUP_TOOL} (expected borg|restic)"
        ;;
esac

log "Out-of-band admin backup prune and verification completed successfully."
