# ==============================================================================
# Virtual Pipe Organ — Production Container Image (Web + FFmpeg Worker)
# ==============================================================================
# Build from repository root:
#   docker build -f deploy/Dockerfile -t virtual-pipe-organ:latest .

# ------------------------------------------------------------------------------
# Stage 1: Dependency Builder (isolated virtualenv)
# ------------------------------------------------------------------------------
FROM python:3.13-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt ./
RUN pip install --upgrade pip \
    && pip install -r requirements.txt

# ------------------------------------------------------------------------------
# Stage 2: Lean Runtime Image
# ------------------------------------------------------------------------------
FROM python:3.13-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    FFMPEG_BIN="/usr/bin/ffmpeg" \
    FFPROBE_BIN="/usr/bin/ffprobe"

# Install FFmpeg (with libopus, aac, flac) and minimal runtime packages, then verify codecs
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
        libpq5 \
        openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && ffmpeg -hide_banner -encoders | grep -q "libopus" \
    && ffmpeg -hide_banner -encoders | grep -qE "[[:space:]]aac[[:space:]]" \
    && ffmpeg -hide_banner -encoders | grep -qE "[[:space:]]flac[[:space:]]"

# Create dedicated non-root application user
RUN groupadd --gid 10001 --system vpo \
    && useradd --uid 10001 --gid vpo --system --home-dir /app --shell /usr/sbin/nologin vpo

WORKDIR /app

# Copy pre-built Python virtualenv from builder
COPY --from=builder /opt/venv /opt/venv

# Copy application source
COPY --chown=vpo:vpo manage.py ./
COPY --chown=vpo:vpo config ./config
COPY --chown=vpo:vpo apps ./apps
COPY --chown=vpo:vpo templates ./templates
COPY --chown=vpo:vpo static ./static

# Prepare runtime data and staticfiles directories owned by non-root user
RUN mkdir -p /app/data/media /app/data/cold_archive /app/data/tmp_transcode /app/data/uploads_small /app/data/logs /app/staticfiles \
    && chown -R vpo:vpo /app/data /app/staticfiles

USER vpo

# Collect and compress static assets via WhiteNoise at image build time
RUN DJANGO_DEBUG=false \
    DJANGO_SECRET_KEY=build-only-collectstatic-placeholder \
    DJANGO_ALLOWED_HOSTS=localhost \
    DATABASE_URL=sqlite:////tmp/collectstatic-build.sqlite3 \
    python manage.py collectstatic --noinput \
    && rm -f /tmp/collectstatic-build.sqlite3

EXPOSE 8000

CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3", "--threads", "2", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-"]
