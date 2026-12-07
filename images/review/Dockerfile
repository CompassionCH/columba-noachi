# Columba review image (story 1.4b): Claude Code through the Python Agent SDK,
# run full-auto as the non-root user `reviewer` (uid 1000, no sudo).
#
# Build from the repo root with columba image-build.
#
# Updates come from rebuilding this image, never from Claude Code's updater.
# The image holds no secret: the launcher passes the proxy token and the
# Context7 key at run time, and the read-only GitHub token as a mounted file.
#
# Odoo 18 (story 2.2): its system packages, wkhtmltopdf, the PostgreSQL 17
# client and its Python dependencies in a separate virtualenv /opt/odoo;
# Chrome for Testing with agent-browser for the tours and the browser
# checks. The Odoo stack itself is not in the image: it is mounted read-only
# at /stack (columba stack sync). Layer order: what changes least comes
# first, so a change to Columba's code rebuilds none of Odoo's layers.

FROM ghcr.io/astral-sh/uv:0.13.5 AS uv

# --- build: the columba package and its runner extra in /opt/columba ------
FROM python:3.12-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/columba \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra runner --no-install-project
COPY columba ./columba
RUN uv sync --frozen --no-dev --extra runner --no-editable

ARG TOOLS_REFRESH
RUN uv pip install --python /opt/columba/bin/python \
      --upgrade-package claude-agent-sdk --upgrade-package pre-commit \
      --upgrade-package ruff claude-agent-sdk pre-commit ruff

# --- odoo-build: Odoo's Python dependencies in /opt/odoo ---------------------
# Same base as the review image, so the virtualenv's interpreter path holds.
# The -dev packages stay in this stage; the review image gets the runtime
# libraries only. pkg-config and libcairo2-dev: pycairo (through rlpycairo)
# may compile (local-infra's Dockerfile.odoo18 explains why reportlab needs it).
FROM python:3.12-slim-bookworm AS odoo-build
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential pkg-config git \
      libpq-dev libxml2-dev libxslt1-dev libldap2-dev libsasl2-dev \
      libjpeg-dev zlib1g-dev libffi-dev libssl-dev libcups2-dev \
      libcairo2-dev \
 && rm -rf /var/lib/apt/lists/*
COPY images/review/odoo-requirements.txt /tmp/odoo-requirements.txt
RUN python -m venv /opt/odoo \
 && /opt/odoo/bin/pip install --no-cache-dir --upgrade pip \
 && /opt/odoo/bin/pip install --no-cache-dir -r /tmp/odoo-requirements.txt

# --- the review image --------------------------------------------------------
FROM python:3.12-slim-bookworm
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl git jq ripgrep \
 && install -d -m 755 /etc/apt/keyrings \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

# Odoo 18's runtime system packages (as local-infra's Dockerfile.odoo18,
# without the -dev ones) and wkhtmltopdf, checked by its SHA-256.
ARG WKHTMLTOX_URL=https://github.com/wkhtmltopdf/packaging/releases/download/0.12.6.1-3/wkhtmltox_0.12.6.1-3.bookworm_amd64.deb
ARG WKHTMLTOX_SHA256=98ba0d157b50d36f23bd0dedf4c0aa28c7b0c50fcdcdc54aa5b6bbba81a3941d
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libpq5 libxml2 libxslt1.1 libldap-2.5-0 libsasl2-2 libjpeg62-turbo \
      zlib1g libffi8 libssl3 libcups2 libcairo2 libzbar0 \
      poppler-utils tesseract-ocr fonts-liberation xfonts-75dpi xfonts-base \
 && curl -fsSL -o /tmp/wkhtmltox.deb "$WKHTMLTOX_URL" \
 && echo "$WKHTMLTOX_SHA256  /tmp/wkhtmltox.deb" | sha256sum -c - \
 && apt-get install -y --no-install-recommends /tmp/wkhtmltox.deb \
 && rm -rf /tmp/wkhtmltox.deb /var/lib/apt/lists/* \
 && wkhtmltopdf --version

# The PostgreSQL 17 client from PGDG (bookworm ships 15, which cannot dump a
# 17 server). Odoo finds pg_dump and psql on PATH.
RUN install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
      https://www.postgresql.org/media/keys/ACCC4CF8.asc \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] http://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" \
      > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends postgresql-client-17 \
 && rm -rf /var/lib/apt/lists/* \
 && psql --version

# Node 22, agent-browser and Chrome for Testing (with its libraries, which
# need root: here, at build time). Chrome moves to /opt/chrome, readable by
# reviewer; Odoo's tours find it through ODOO_BROWSER_BIN, agent-browser
# through AGENT_BROWSER_EXECUTABLE_PATH. Without CAP_SYS_ADMIN Chrome's
# sandbox cannot start: both run it with --no-sandbox (Odoo does on its own),
# and without /dev/shm, which Docker keeps small.
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && npm install -g --no-fund --no-audit agent-browser@0.44.0 \
 && apt-get update \
 && agent-browser install --with-deps \
 && rm -rf /var/lib/apt/lists/* \
 && chrome=$(find /root/.agent-browser/browsers -type f -name chrome -perm -u+x | head -n 1) \
 && test -n "$chrome" \
 && mv "$(dirname "$chrome")" /opt/chrome \
 && rm -rf /root/.agent-browser /root/.npm \
 && chmod -R a+rX /opt/chrome \
 && /opt/chrome/chrome --version

ENV ODOO_BROWSER_BIN=/opt/chrome/chrome \
    AGENT_BROWSER_EXECUTABLE_PATH=/opt/chrome/chrome \
    AGENT_BROWSER_ARGS=--no-sandbox,--disable-dev-shm-usage \
    AGENT_BROWSER_NO_VERSION_CHECK=1

# Odoo's dependencies, then a check that the compiled ones find their
# runtime libraries here.
COPY --from=odoo-build /opt/odoo /opt/odoo
RUN /opt/odoo/bin/python -c "import psycopg2, lxml.etree, ldap, cups, cairo, \
PIL, reportlab, gevent, pyzbar.pyzbar, websocket, googleapiclient"

# Story 3.2 D6: the agents' read-only GitHub token is a file the controller
# renews during phase A and empties at the hand-over (/review/github/token,
# mounted read-only), never an environment variable. A gh wrapper ahead of
# /usr/bin/gh and git's credential helper for github.com read it on each use.
RUN printf '%s\n' '#!/bin/sh' \
      'GH_TOKEN="$(cat /review/github/token 2>/dev/null)"' \
      'export GH_TOKEN' \
      'exec /usr/bin/gh "$@"' > /usr/local/bin/gh \
 && chmod 755 /usr/local/bin/gh \
 && git config --system credential.https://github.com.helper \
      '!f() { test "$1" = get || exit 0; echo username=x-access-token; printf "password=%s\n" "$(cat /review/github/token 2>/dev/null)"; }; f'

COPY --from=build /opt/columba /opt/columba

# Story 7.4a: odoo-env, the review agent's only way to run Odoo (ADR 0011).
RUN printf '%s\n' '#!/bin/sh' \
      'exec /opt/columba/bin/python -m columba.runner.odoo_env "$@"' > /usr/local/bin/odoo-env \
 && chmod 755 /usr/local/bin/odoo-env

# The SDK's linux x86_64 wheel bundles the Claude Code CLI: link it, no
# separate install. The clones are mounted from the host, owned by another
# uid: git may still read them.
RUN ln -s /opt/columba/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
      /usr/local/bin/claude \
 && claude --version \
 && git config --system --add safe.directory /review/base \
 && git config --system --add safe.directory /review/head \
 && git config --system --add safe.directory /review/pr \
 && git config --system --add safe.directory '/review/companions/*' \
 && useradd --uid 1000 --user-group --create-home --shell /bin/bash reviewer

ENV PATH=/opt/columba/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1

USER reviewer
WORKDIR /review
CMD ["python", "-m", "columba.runner"]
