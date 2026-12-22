# Official Radicale image plus the app-password auth plugin.
#   docker build -f docker/radicale.Dockerfile -t radicale-oauth-webview-radicale .
# RUN --mount below needs BuildKit, the default builder of docker build (Docker 23.0
# and later), Compose v2 and buildx.

# Only the files the package build needs. The final stage mounts this stage for one
# RUN instead of copying it, so no image layer contains the sources.
FROM scratch AS pkgsrc
COPY pyproject.toml README.md LICENSE.md docker/requirements-build.txt /
COPY src /src

# The base image is pinned by tag and digest, so builds are reproducible and
# Dependabot can update the pin. To use another Radicale release, edit this line.
FROM ghcr.io/kozea/radicale:3.9.3@sha256:93f3677e53cab716562b33fa377457ffc994f684ef7df3764ec391bc51b42797

ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=unknown
LABEL org.opencontainers.image.title="radicale-oauth-webview (radicale)" \
      org.opencontainers.image.description="Radicale with the per-device app password auth plugin" \
      org.opencontainers.image.source="https://github.com/hometinker12/radicale-oauth-webview" \
      org.opencontainers.image.licenses="GPL-3.0-or-later" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

USER root
# The mount is writable so pip can build in place; BuildKit discards what is
# written to it when the RUN ends. The build backend (setuptools) comes from hashed
# pins and goes into a tmpfs: no image layer keeps it, and it is never installed into
# /app, so a setuptools that a later base image may ship there stays as it is. The
# package itself is installed without resolving or downloading anything.
RUN --mount=type=bind,from=pkgsrc,target=/src,rw \
    --mount=type=tmpfs,target=/buildtools \
    /app/bin/python -m pip install --no-cache-dir --require-hashes --target /buildtools \
        -r /src/requirements-build.txt \
    && PYTHONPATH=/buildtools /app/bin/python -m pip install --no-cache-dir --no-deps \
        --no-build-isolation /src
USER radicale

ENV RADICALE_APPPASS_DB=/var/lib/radicale/apppass/apppass.db
# /.well-known/caldav answers 301 without authentication.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:5232/.well-known/caldav)" = "301" ] || exit 1
