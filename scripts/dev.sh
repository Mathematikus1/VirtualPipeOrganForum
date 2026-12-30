#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT_DIR}"

if [ ! -x ".venv/bin/python" ]; then
    echo "Error: .venv/bin/python not found. Run ./scripts/setup_local.sh first." >&2
    exit 1
fi

WEB_PID=""
WORKER_PID=""
CLEANED_UP=0

cleanup() {
    if [ "${CLEANED_UP}" -eq 1 ]; then
        return
    fi
    CLEANED_UP=1
    echo ""
    echo "==> Stopping Virtual Pipe Organ web server and media worker..."
    for pid in "${WEB_PID}" "${WORKER_PID}"; do
        if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
            kill -TERM "${pid}" 2>/dev/null || true
        fi
    done
    for pid in "${WEB_PID}" "${WORKER_PID}"; do
        if [ -n "${pid}" ]; then
            wait "${pid}" 2>/dev/null || true
        fi
    done
    echo "==> Stopped cleanly."
}

trap cleanup INT TERM EXIT

echo "==> Starting Django development server on http://127.0.0.1:8000/"
.venv/bin/python manage.py runserver 127.0.0.1:8000 &
WEB_PID=$!

echo "==> Starting media pipeline worker (poll_interval=1.5s, purge_expired enabled)"
.venv/bin/python manage.py run_worker --poll-interval 1.5 --purge-expired &
WORKER_PID=$!

echo "==> Both processes running (web PID=${WEB_PID}, worker PID=${WORKER_PID}). Press Ctrl-C to stop."

wait -n "${WEB_PID}" "${WORKER_PID}"
EXIT_CODE=$?
exit "${EXIT_CODE}"
