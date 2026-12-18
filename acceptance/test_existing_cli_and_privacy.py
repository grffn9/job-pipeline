"""Acceptance tests for existing CLI commands, vanilla UI assets, and privacy rules."""

from __future__ import annotations

import re
import subprocess
import sys

from acceptance.conftest import REPO_ROOT, Client, isolated_env


def test_existing_cli_commands_keep_working(tmp_path):
    env = isolated_env(tmp_path)
    for args in (
        ["--help"],
        ["list", "--help"],
        ["scan", "--help"],
        ["apply", "--help"],
        ["models"],
        ["accounts"],
        ["usage"],
        ["prefs", "from-survey", "--help"],
    ):
        proc = subprocess.run(
            [sys.executable, "-m", "job_pipeline.cli", *args],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"CLI {' '.join(args)} failed: {proc.stderr}"


def test_ui_uses_vanilla_assets_without_cdn_and_strips_server_paths_from_errors(
    app_server, tmp_path
):
    anon = Client(app_server.port)
    status, _, signin_html = anon.get("/signin")
    assert status == 200
    assert re.findall(r'(?:src|href)="https?://[^"]+"', signin_html, flags=re.IGNORECASE) == []

    owner = Client(app_server.port)
    owner.sign_up_owner()

    for path in ("/", "/account"):
        status, _, html = owner.get(path)
        assert status == 200
        # No external CDN script or stylesheet references.
        external_refs = re.findall(r'(?:src|href)="https?://[^"]+"', html, flags=re.IGNORECASE)
        assert external_refs == [], f"External CDN/asset ref found on {path}: {external_refs}"

    # Error responses must not leak the server's local filesystem path.
    status, _, err_body = owner.post("/api/nonexistent-endpoint", {})
    assert status >= 400
    assert str(tmp_path) not in str(err_body)
