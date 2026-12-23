# Web calendar (OIDC sign-in, calendar/task views, settings).
#   docker build -f docker/web.Dockerfile -t radicale-oauth-webview-web .
# Both stages pin the base image by tag and digest, so every build starts from the
# same image and Dependabot can update the pins. Keep the two FROM lines identical.
FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b AS build
RUN python -m venv /venv
# Dependencies and the build backend (setuptools) come from hashed pins; see the README
# for how to regenerate them. The package itself is installed without resolving or
# downloading anything, then setuptools and pip are removed so they stay out of the
# image.
COPY docker/requirements-web.txt docker/requirements-build.txt /
RUN /venv/bin/pip install --no-cache-dir --require-hashes -r /requirements-web.txt -r /requirements-build.txt
COPY pyproject.toml README.md LICENSE.md /src/
COPY src /src/src
RUN /venv/bin/pip install --no-cache-dir --no-deps --no-build-isolation /src \
    && /venv/bin/pip uninstall -y setuptools pip

FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b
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

# The pinned base image holds busybox and SQLite packages with vulnerabilities that
# Alpine has since fixed (CVE-2026-124747, CVE-2026-119586), so upgrade just those.
# No versions: Alpine's repository drops old ones, which would break a later build.
# This layer therefore depends on the day of the build (a cached one isn't run again).
# It can go once the base image has the fixes.
RUN apk upgrade --no-cache busybox busybox-binsh ssl_client sqlite-libs

# pip carries a copy of setuptools' pkg_resources that the image scan reports
# (CVE-2025-47273), and nothing here runs it. /venv has none (see above); remove the
# base Python's, and the wheel ensurepip would bring it back from. The base image's
# layers still hold the files, so this step doesn't make the image smaller.
RUN /usr/local/bin/python -m pip uninstall -y pip \
    && rm -r /usr/local/lib/python3.*/ensurepip/_bundled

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
# The access log has the request target without its query string (%(U)s, not
# the default's request line): the sign-in callback's query holds the OIDC
# authorization code. AccessLogger makes %(U)s the target as sent, still
# percent-encoded and without a user:password@, makes %(u)s always "-" (not a
# Basic auth user name), escapes all but printable ASCII
# in every field, so a request can't write a newline into the access log, and
# leaves the query out of gunicorn's error log messages that quote a request.
# The access log record's arguments hold only the atoms the format names, so a
# failing log handler can't print a header or the query from them.
# (With a --logger-class, gunicorn no longer switches to its statsd logger by
# itself when --statsd-host is set.)
# Four threads in each worker (gthread), so a few requests waiting on Radicale or
# the identity provider don't block the others (a worker whose threads are all
# busy still accepts connections, which then wait for it); calendar data is still
# read one request at a time (calview.expansion_turn). --keep-alive 0 keeps one
# request per connection, as before: threads would otherwise turn keep-alive on.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", \
     "--threads", "4", "--keep-alive", "0", \
     "--access-logfile", "-", \
     "--logger-class", "radicale_oauth_webview.web.accesslog.AccessLogger", \
     "--access-logformat", "%(h)s %(l)s %(u)s %(t)s \"%(m)s %(U)s %(H)s\" %(s)s %(b)s \"%(f)s\" \"%(a)s\"", \
     "radicale_oauth_webview.web:create_app()"]
