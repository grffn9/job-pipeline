# Developing

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The browser tests (marked `browser`: the `job-pipeline ui` page in `tests/test_ui.py`, and the
`tests/test_*_browser.py` files) run in the same `uv run pytest`. The page's tests drive headless
Playwright Chromium, else Chrome, else Edge; `apply --fill`'s try Chrome and Edge first, as the
command does. They are skipped when none starts. Playwright comes with `uv sync`; add its Chromium
once:

```bash
uv run playwright install chromium
```

CI runs them in a job of their own (`uv run pytest -m browser`) with `REQUIRE_BROWSER=1`, which
fails a browser test that would be skipped.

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

`.github/workflows/macos.yml` runs the test suite, with the browser tests in a job of their own, and
the acceptance tests on macOS every Monday and by hand (`gh workflow run macos.yml`), but not on each
pull request, where it would add minutes. It installs LibreOffice for `tests/test_libreoffice.py`
and Playwright's Chromium for the browser tests.
