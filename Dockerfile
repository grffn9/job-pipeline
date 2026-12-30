FROM ghcr.io/astral-sh/uv:0.14.0 AS uv
FROM node:26-trixie-slim AS node
# The stand-ins for Garamond, Cambria and Georgia that the one-page check measures resumes in
# (deploy/fonts/build.py), from open fonts at a fixed commit of Google Fonts.
FROM python:3.15.3-slim AS fonts
ARG GOOGLE_FONTS=https://raw.githubusercontent.com/google/fonts/864875888974aa015af347e98cc850a51c31e73c/ofl
ADD --checksum=sha256:ef9512f92f6d579e5dc75af59a5a4b1b8b47d2eda89e00b954d44520e5369027 ${GOOGLE_FONTS}/ebgaramond/EBGaramond%5Bwght%5D.ttf /src/EBGaramond.ttf
ADD --checksum=sha256:bba2c4499c93c9612b90b9825d32b07da52fce2fe57562a1eb6b833553f93c4e ${GOOGLE_FONTS}/ebgaramond/EBGaramond-Italic%5Bwght%5D.ttf /src/EBGaramond-Italic.ttf
ADD --checksum=sha256:4daecea457258c9ebeb8bc99ed3fd24353618bfad3ea4b93fa0b5d0468fc04e4 ${GOOGLE_FONTS}/gelasio/Gelasio%5Bwght%5D.ttf /src/Gelasio.ttf
ADD --checksum=sha256:52559e845a4d33514e5f93bb9ae7dbeae1894a53f2c565a15f18af40cd337c09 ${GOOGLE_FONTS}/gelasio/Gelasio-Italic%5Bwght%5D.ttf /src/Gelasio-Italic.ttf
ADD --checksum=sha256:f1e899278b7b4491aba5b6a8253c4b04c050cc59b21865be5c37559a775153cd ${GOOGLE_FONTS}/caladea/Caladea-Regular.ttf /src/
ADD --checksum=sha256:ae3cb2dcbc925809dd29d2a44e9802211cab66be541bacbfc9c08c74b27c3742 ${GOOGLE_FONTS}/caladea/Caladea-Bold.ttf /src/
ADD --checksum=sha256:4359a8e24f748b6447b1ff6d7a174febe70961d29f8bb8634b56dacd740a3deb ${GOOGLE_FONTS}/caladea/Caladea-Italic.ttf /src/
ADD --checksum=sha256:ccabaa7b7e2fdf253d2b1a5fa699dd8a3df8d835a9eb285ad82631a677eb76c0 ${GOOGLE_FONTS}/caladea/Caladea-BoldItalic.ttf /src/
RUN pip install --no-cache-dir fonttools==4.60.1
COPY deploy/fonts /fonts
RUN python /fonts/build.py build /src /out
FROM python:3.15.3-slim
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
        fonts-dejavu-core fonts-crosextra-carlito bubblewrap socat git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=fonts /out/ /usr/local/share/fonts/resume/
COPY deploy/fonts/65-resume.conf /etc/fonts/conf.d/
RUN chmod -R a+rX /usr/local/share/fonts /etc/fonts/conf.d && fc-cache -f
ARG CLAUDE_CODE_VERSION=2.1.268
# GitHub's Copilot CLI: what an account's own Copilot plan runs through (its Profile's Sign in
# with GitHub), and the server's own copilot backend.
ARG COPILOT_CLI_VERSION=1.0.112
# OpenAI's Codex CLI: what builds packets for an account on its own OpenAI key alone, in its own
# sandbox (bubblewrap too). tests/test_codex_agent.py's checks ran against this version: its
# permission profiles are in beta, so read its release notes before raising it.
ARG CODEX_CLI_VERSION=0.179.0
# Google's Gemini CLI: what builds packets for an account on its own Gemini key alone, with none of
# its own tools (gemini_agent). tests/test_gemini_sandbox.py's checks ran against this version:
# run them again before raising it.
ARG GEMINI_CLI_VERSION=0.74.1
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
        "@github/copilot@${COPILOT_CLI_VERSION}" \
        "@openai/codex@${CODEX_CLI_VERSION}" \
        "@google/gemini-cli@${GEMINI_CLI_VERSION}" && npm cache clean --force
# The browser agent behind the review's Read it in a browser (`job-pipeline read-form
# --headless`): Playwright MCP, pinned to agent_fill.PLAYWRIGHT_MCP_VERSION (tests/test_deploy.py
# keeps the two equal), whose playwright-mcp command agent_fill.mcp_config runs instead of npx
# fetching it, and the system libraries of the Chromium its own playwright-core drives (the
# browser itself is installed as appuser below, in its home).
ARG PLAYWRIGHT_MCP_VERSION=0.0.87
RUN npm install -g "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}" \
    && node "$(npm root -g)/@playwright/mcp/node_modules/playwright-core/cli.js" \
        install-deps chromium \
    && rm -rf /var/lib/apt/lists/* && npm cache clean --force
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
COPY package.json package-lock.json ./
# model-backends comes from a local checkout in the build context's `dev/model-backends` when one
# is there (built if it has no dist/), else from GitHub as package-lock.json locks it. The lock
# names it by an ssh URL, so it is fetched over https: no account, key or token is needed.
RUN --mount=type=bind,source=.,target=/ctx \
    git config --global url."https://github.com/".insteadOf ssh://git@github.com/ \
    && git config --global --add url."https://github.com/".insteadOf git@github.com: \
    && npm ci --omit=dev \
    && if [ -f /ctx/dev/model-backends/package.json ]; then \
        rm -rf node_modules/model-backends \
        && mkdir node_modules/model-backends \
        && (cd /ctx/dev/model-backends && tar --exclude=./node_modules --exclude=./.git -cf - .) \
            | tar -xf - -C node_modules/model-backends \
        && if [ ! -f node_modules/model-backends/dist/index.js ]; then \
            (cd node_modules/model-backends && npm install --no-save --no-package-lock \
                && npm run build); fi; \
    fi \
    && git config --global --unset-all url."https://github.com/".insteadOf \
    && npm cache clean --force
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
# The seeds for the data volume's own copies, which the ui adds the job boards Setup finds to:
# copied to /data on first start, never over a copy that is already there.
COPY sources.yaml companies.md ./
RUN useradd --create-home --uid 10001 appuser && mkdir /data && chown appuser:appuser /data
COPY deploy/selfcheck.sh /usr/local/bin/selfcheck
USER appuser
RUN fc-match Garamond | grep -q "Resume Garamond"
# Chrome for Testing, the build Playwright MCP's `--browser chromium` starts (no headless shell:
# that one runs only without a channel), in appuser's ~/.cache/ms-playwright, where it finds it
# with nothing but HOME. Started once here, so a missing system library fails the build.
RUN playwright-mcp install-browser --no-shell chromium \
    && timeout 120 "$(echo ~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome)" \
        --headless --no-sandbox --disable-gpu --dump-dom about:blank >/dev/null
# JOB_PIPELINE_BROWSER: the image's one browser, for the agent's `--browser`.
ENV PATH="/app/.venv/bin:$PATH" NODE_PATH="/app/node_modules" \
    JOB_PIPELINE_BROWSER=chromium \
    JOB_PIPELINE_DB=/data/jobs.db JOB_PIPELINE_APPLICATIONS=/data/applications \
    JOB_PIPELINE_PROFILES=/data/profiles JOB_PIPELINE_RUNS=/data/runs \
    JOB_PIPELINE_SOURCES=/data/sources.yaml JOB_PIPELINE_COMPANIES=/data/companies.md \
    DISABLE_AUTOUPDATER=1
# Reports missing Node, model-backends or soffice, then starts the command.
ENTRYPOINT ["selfcheck"]
CMD ["job-pipeline", "ui", "--no-browser"]
