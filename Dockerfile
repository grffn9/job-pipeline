FROM ghcr.io/astral-sh/uv:0.7.13 AS uv
FROM python:3.12.11-slim
COPY --from=uv /uv /uvx /bin/
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
RUN useradd --create-home --uid 10001 appuser && mkdir /data && chown appuser:appuser /data
USER appuser
ENV PATH="/app/.venv/bin:$PATH" JOB_PIPELINE_DB=/data/jobs.db JOB_PIPELINE_ONBOARDING=/data/onboarding JOB_PIPELINE_APPLICATIONS=/data/applications \n    JOB_PIPELINE_PROFILES=/data/profiles JOB_PIPELINE_RUNS=/data/runs
CMD ["job-pipeline", "ui", "--db", "/data/jobs.db", "--no-browser"]
