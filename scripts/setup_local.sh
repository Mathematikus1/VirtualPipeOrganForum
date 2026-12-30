#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT_DIR}"

echo "==> Setting up Virtual Pipe Organ local reference environment in ${ROOT_DIR}"

if [ ! -d ".venv" ]; then
    echo "==> Creating Python virtual environment (.venv)..."
    python3 -m venv .venv
else
    echo "==> Using existing virtual environment (.venv)"
fi

echo "==> Installing Python dependencies from requirements.txt..."
.venv/bin/pip install -r requirements.txt

if [ ! -f ".env" ]; then
    echo "==> Copying .env.example -> .env"
    cp .env.example .env
else
    echo "==> Keeping existing .env"
fi

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
    echo "WARNING: ffmpeg and/or ffprobe were not found on PATH." >&2
    echo "Install ffmpeg (e.g. 'sudo apt install ffmpeg' or 'brew install ffmpeg') before seeding audio." >&2
fi

echo "==> Running database migrations..."
.venv/bin/python manage.py migrate --noinput

echo "==> Seeding idempotent demo dataset (with real Opus/AAC streams & verified FLAC cold archive)..."
.venv/bin/python manage.py seed_demo

echo ""
echo "Setup complete! Start the local dev server + audio worker with:"
echo "  ./scripts/dev.sh"
echo ""
echo "Then open http://127.0.0.1:8000/ in your browser."
