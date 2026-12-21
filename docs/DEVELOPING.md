# Developing

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The browser tests (the `job-pipeline ui` page in `tests/test_ui.py`, and `apply --fill` in
`tests/test_fill_browser.py`) run in the same `uv run pytest`. They drive headless Chrome, else
Edge, else Playwright's own Chromium, and are skipped when none of them starts. Playwright comes
with `uv sync`; with neither Chrome nor Edge installed, add Chromium once:

```bash
uv run playwright install chromium
```

Each browser test has a time limit (`BROWSER_TIMEOUT` in `tests/conftest.py`, through
pytest-timeout), so one that hangs fails instead of stalling the suite. Windows has no alarm
signal, so there the limit ends the whole run and prints each thread's stack.

The Word export (`pages.py`) is tested without Word: its PowerShell script is pinned, and
`subprocess.run` is replaced. To open the real Word once, on a Windows machine that has it,
set `JOB_PIPELINE_REAL_WORD=1` and run `uv run pytest tests/test_pages.py`.

`tests/test_libreoffice.py` runs the one-page check with the real LibreOffice, and is skipped where
`soffice` isn't installed. `.github/workflows/image.yml` runs it inside the image on every PR.

CI (`.github/workflows/ci.yml`) runs lint, the test suite in parallel groups and the acceptance
tests on Ubuntu. `.github/workflows/image.yml` builds the Docker image.
