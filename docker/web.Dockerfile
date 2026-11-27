# Web calendar (OIDC sign-in, calendar/task views, settings).
#   docker build -f docker/web.Dockerfile -t radicale-oauth-webview-web .
ARG PYTHON_VERSION=3.13

FROM python:${PYTHON_VERSION}-alpine AS build
RUN python -m venv /venv
COPY pyproject.toml README.md LICENSE.md /src/
COPY src /src/src
RUN /venv/bin/pip install --no-cache-dir "/src[web]"

FROM python:${PYTHON_VERSION}-alpine
ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=unknown
LABEL org.opencontainers.image.title="radicale-oauth-webview (web)" \
      org.opencontainers.image.description="OIDC-protected web calendar and app password manager for Radicale" \
      org.opencontainers.image.source="https://github.com/hometinker12/radicale-oauth-webview" \
      org.opencontainers.image.licenses="GPL-3.0-or-later" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

# Same uid as the radicale user so both containers can write the shared SQLite db.
RUN addgroup -g 1000 web && adduser -D -u 1000 -G web web
COPY --from=build /venv /venv
ENV PATH="/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RADICALE_APPPASS_DB=/data/apppass.db \
    # gunicorn writes a control socket under $HOME; the root fs may be read-only.
    HOME=/tmp

USER web
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD wget -qO- http://127.0.0.1:8000/healthz || exit 1
# X-Forwarded-* from the reverse proxy is handled by ProxyFix inside the app.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", \
     "--access-logfile", "-", "radicale_oauth_webview.web:create_app()"]
