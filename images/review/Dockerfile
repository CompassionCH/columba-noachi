# Columba review image (story 1.4b): Claude Code through the Python Agent SDK,
# run full-auto as the non-root user `reviewer` (uid 1000, no sudo).
#
# Build from the repo root with columba image-build.
#
# Updates come from rebuilding this image, never from Claude Code's updater.
# The image holds no secret: the launcher passes the proxy token, the
# read-only GitHub token and the Context7 key at run time.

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

# Odoo 18 runtime layer (PostgreSQL client, Odoo's system and Python
# dependencies) goes here: story 2.2.
# Chrome for the E2E checks goes here: story 2.3.

COPY --from=build /opt/columba /opt/columba

# The SDK's linux x86_64 wheel bundles the Claude Code CLI: link it, no
# separate install. The clones are mounted from the host, owned by another
# uid: git may still read them.
RUN ln -s /opt/columba/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude \
      /usr/local/bin/claude \
 && claude --version \
 && git config --system --add safe.directory /review/base \
 && git config --system --add safe.directory /review/head \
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
