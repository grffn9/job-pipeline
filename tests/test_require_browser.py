"""REQUIRE_BROWSER (tests/conftest.py): CI's browser job fails, not skips, without a browser."""

from pathlib import Path

import pytest
from test_ui import _run_isolated_pytest

CONFTEST = (
    "import importlib.util, os\n"
    "path = os.environ['REPO_CONFTEST']\n"
    "spec = importlib.util.spec_from_file_location('repo_conftest', path)\n"
    "repo_conftest = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(repo_conftest)\n"
    "pytest_collection_modifyitems = repo_conftest.pytest_collection_modifyitems\n"
    "pytest_runtest_makereport = repo_conftest.pytest_runtest_makereport\n"
    "pytest_make_collect_report = repo_conftest.pytest_make_collect_report\n"
)
NO_BROWSER = (
    "import pytest\n"
    "@pytest.fixture\n"
    "def browser():\n"
    "    pytest.skip('no browser starts')\n"
    "def test_page(browser):\n"
    "    pass\n"
)


def run(tmp_path, required, **files):
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    for name, text in files.items():
        (suite / f"{name}.py").write_text(text, encoding="utf-8")
    env = {
        "REPO_CONFTEST": str(Path(__file__).with_name("conftest.py")),
        "REQUIRE_BROWSER": "1" if required else "",
    }
    return _run_isolated_pytest(suite, suite, tmp_path / "tmp", env)


def test_a_skipped_browser_test_fails_only_where_a_browser_is_required(tmp_path):
    plain = "import pytest\ndef test_other():\n    pytest.skip('not a browser test')\n"
    files = {"test_a_browser": NO_BROWSER, "test_plain": plain}
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    result = run(tmp_path / "on", True, **files)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "1 skipped, 1 error" in result.stdout
    assert "no browser starts" in result.stdout
    result = run(tmp_path / "off", False, **files)
    assert result.returncode == 0 and "2 skipped" in result.stdout, result.stdout


@pytest.mark.parametrize("required", [True, False])
def test_a_browser_file_skipped_whole_fails_where_a_browser_is_required(tmp_path, required):
    files = {"test_a_browser": "import pytest\npytest.importorskip('no_such_playwright')\n"}
    result = run(tmp_path, required, **files)
    out = result.stdout + result.stderr
    assert "no_such_playwright" in out if required else "1 skipped" in out, out
    assert ("1 error" in out) == required, out
    assert result.returncode in ((1, 2) if required else (0, 5)), out
