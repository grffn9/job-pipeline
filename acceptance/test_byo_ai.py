"""Acceptance tests for bring-your-own-AI via model-backends."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest

from acceptance import conftest
from acceptance.conftest import REPO_ROOT, Client

_SKIP_DIRS = {"node_modules", ".venv", ".git", "acceptance"}


def _node_projects_depending_on_model_backends():
    """Yield app directories whose package.json declares a model-backends dependency."""
    for manifest in REPO_ROOT.rglob("package.json"):
        rel_parts = manifest.relative_to(REPO_ROOT).parts
        if any(part in _SKIP_DIRS for part in rel_parts):
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for section in ("dependencies", "optionalDependencies", "devDependencies"):
            if "model-backends" in (data.get(section) or {}):
                yield manifest.parent
                break


def test_model_backends_package_is_installed():
    # model-backends (local `dev` folder or GitHub grffn9/model-backends) is a Node.js ESM
    # package, so the app may use it from Python only if it also ships a Python module, or
    # through Node. Either way it must be installed and loadable from this repository.
    py = subprocess.run(
        [sys.executable, "-c", "import model_backends; print(model_backends.__file__)"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if py.returncode == 0:
        return

    projects = list(_node_projects_depending_on_model_backends())
    assert projects, (
        "model-backends must be installed: no Python `model_backends` module and no "
        "package.json in the repository declares a `model-backends` dependency"
    )
    node = shutil.which("node")
    assert node, "model-backends is a Node.js package, but `node` is not on PATH"

    errors = []
    for project in projects:
        proc = subprocess.run(
            [
                node,
                "--input-type=module",
                "-e",
                "const m = await import('model-backends');"
                " if (!Object.keys(m).length) throw new Error('empty module');",
            ],
            cwd=str(project),
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            return
        errors.append(f"{project}: {proc.stderr.strip()}")
    raise AssertionError("model-backends must be installed and importable: " + "; ".join(errors))


def test_invited_user_has_no_shared_host_ai_and_is_prompted_to_connect(app_server):
    _assert_invited_user_has_no_shared_host_ai(app_server)


@pytest.mark.parametrize("setting", ["AI_ALLOWED_EMAILS=*", "JOB_PIPELINE_WEB_HOST_AI=1"])
def test_repo_dotenv_cannot_reenable_host_ai(tmp_path, monkeypatch, setting):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".env").write_text(setting + "\n", encoding="utf-8")
    monkeypatch.setattr(conftest, "REPO_ROOT", checkout)
    isolated = tmp_path / "server"
    isolated.mkdir()
    port = conftest.free_port()
    server = conftest.ServerHandle(isolated, port, conftest.isolated_env(isolated, port=port))
    try:
        server.start()
        _assert_invited_user_has_no_shared_host_ai(server)
    finally:
        server.stop()


def _assert_invited_user_has_no_shared_host_ai(app_server):
    owner = Client(app_server.port)
    owner.sign_up_owner()
    code = owner.invite("friend@example.com")

    friend = Client(app_server.port)
    friend.sign_up_invited("friend@example.com", "Friend", code)

    status, _, me = friend.get("/api/auth/me")
    assert status == 200
    assert me.get("ai") is False

    status, _, ai_state = friend.get("/api/ai-key")
    assert status == 200
    assert ai_state.get("saved") is False
    assert not any(p.get("connected") for p in ai_state.get("providers", []))

    # The web UI HTML/JS exposes AI provider connection controls.
    status, _, html = friend.get("/")
    assert status == 200
    assert "Your AI" in html or "AI provider" in html
