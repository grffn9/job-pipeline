FROM ghcr.io/astral-sh/uv:0.7.13 AS uv
FROM node:22-trixie-slim AS node
FROM python:3.12.11-slim
COPY --from=uv /uv /uvx /bin/
# Apply's agent is Claude Code, which runs on Node. It writes the documents with Python through
# uv, and job-pipeline exports them to PDF with LibreOffice for the one-page check. It signs in with
# CLAUDE_CODE_OAUTH_TOKEN (see docs/DEPLOY.md). bubblewrap and socat are Claude Code's Linux
# sandbox for the agent's shell, which docker-compose.yml turns on (see docs/DEPLOY.md).
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && apt-get update \
    && apt-get install -y --no-install-recommends libreoffice-writer-nogui fonts-liberation \
        fonts-dejavu-core bubblewrap socat \
    && rm -rf /var/lib/apt/lists/*
ARG CLAUDE_CODE_VERSION=2.1.268
# GitHub's Copilot CLI: what an account's own Copilot plan runs through (its Profile's Sign in
# with GitHub), and the server's own copilot backend.
ARG COPILOT_CLI_VERSION=1.0.112
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
        "@github/copilot@${COPILOT_CLI_VERSION}" && npm cache clean --force
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
# The seeds for the data volume's own copies, which the ui adds the job boards Setup finds to:
# copied to /data on first start, never over a copy that is already there.
COPY sources.yaml companies.md ./
RUN useradd --create-home --uid 10001 appuser && mkdir /data && chown appuser:appuser /data
USER appuser
ENV PATH="/app/.venv/bin:$PATH" JOB_PIPELINE_DB=/data/jobs.db JOB_PIPELINE_APPLICATIONS=/data/applications \
    JOB_PIPELINE_PROFILES=/data/profiles JOB_PIPELINE_RUNS=/data/runs \
    JOB_PIPELINE_SOURCES=/data/sources.yaml JOB_PIPELINE_COMPANIES=/data/companies.md \
    DISABLE_AUTOUPDATER=1
CMD ["job-pipeline", "ui", "--no-browser"]
