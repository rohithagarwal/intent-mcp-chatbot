# syntax=docker/dockerfile:1

# --- Build stage: compile TypeScript + Vite static bundle ---
FROM node:22-alpine AS builder

WORKDIR /build

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/index.html frontend/tsconfig.json frontend/tsconfig.app.json frontend/tsconfig.node.json frontend/vite.config.ts ./
COPY frontend/src ./src

# Built bundle calls same-origin relative /api/* and /health routes behind Caddy.
ENV VITE_API_BASE_URL=""
RUN npm run build

# --- Runtime stage: non-root static nginx server on internal port 8080 ---
FROM nginxinc/nginx-unprivileged:1.27-alpine AS runtime

COPY --chown=101:101 deploy/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY --from=builder --chown=101:101 /build/dist /usr/share/nginx/html

USER 101
EXPOSE 8080
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz"]
