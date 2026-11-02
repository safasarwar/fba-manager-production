# syntax=docker/dockerfile:1
# FBA Manager - MOCK-LOCKED DEMO IMAGE (one container serves the dashboard and the API).
# Build:  docker build -t fba-manager-demo .
# This image can never run in live Amazon mode: it contains /app/backend/MOCK_LOCK (see
# backend/app/config.py). A live deployment would need a deliberately different build.

# --- 1. Build the dashboard (exact versions from package-lock.json) ---------------------------
FROM node:24-slim AS dashboard
WORKDIR /build/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard/ ./
RUN npm run build

# --- 2. Runtime ---------------------------------------------------------------------------------
FROM python:3.14-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app/backend
COPY backend/requirements.lock ./
# --no-deps + pip check: install exactly the locked set and fail the build if anything is missing.
RUN pip install --no-deps -r requirements.lock && pip check

COPY backend/app ./app
COPY --from=dashboard /build/dashboard/dist /app/dashboard/dist
COPY deploy/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY deploy/fba /usr/local/bin/fba

# The lock file is part of the image: environment variables cannot switch this build to live.
RUN echo "Mock-locked demo image: live Amazon mode, live mutations and Amazon credentials are refused." \
        > /app/backend/MOCK_LOCK \
 && sed -i 's/\r$//' /usr/local/bin/entrypoint.sh /usr/local/bin/fba \
 && chmod 0755 /usr/local/bin/entrypoint.sh /usr/local/bin/fba \
 && useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin fba \
 && mkdir -p /data && chown fba:fba /data

ENV APP_MODE=mock \
    MOCK_LOCK=true \
    ENVIRONMENT=production \
    DATA_DIR=/data \
    LOG_DIR=/data/logs \
    DASHBOARD_DIST=/app/dashboard/dist

EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
# The supervisor runs the web server (uvicorn, one worker: SQLite) and - only when
# SCHEDULER_ENABLED=true - the interval scheduler as a second, restarted-on-exit process.
# See backend/app/supervisor.py. Stop with SIGTERM; allow ~35 s for a graceful stop.
CMD ["python", "-m", "app.supervisor"]
