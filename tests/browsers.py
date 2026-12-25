"""Starting a browser for the browser tests (Playwright)."""

import pytest


def launch(playwright):
    """Headless: Playwright's own Chromium, the one its version is tested with, else the
    machine's Chrome or Edge. Skips the test when none starts, which fails it instead where
    conftest.REQUIRE_BROWSER is set."""
    problems = []
    for channel in (None, "chrome", "msedge"):
        try:
            return playwright.chromium.launch(channel=channel, headless=True)
        except Exception as e:  # noqa: BLE001 - try the next browser
            problems.append(f"{channel or 'chromium'}: {str(e).splitlines()[0]}")
    pytest.skip("couldn't start a browser (" + "; ".join(problems) + ")")
