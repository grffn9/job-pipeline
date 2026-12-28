"""Shared fixtures for end-to-end acceptance tests.

Each test runs against an isolated temporary workspace and a free localhost port
so multiple copies of the repository can run acceptance tests concurrently
without sharing databases, files, or ports.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

REPO_ROOT = Path(__file__).resolve().parent.parent
OWNER_EMAIL = "owner@example.com"
DEFAULT_PASSWORD = "correct-horse-battery-staple"
# Generous, for a loaded PC: a server that exits early is reported at once, so only one that hangs
# takes this long to fail.
START_SECONDS = 120.0
ANSWER_SECONDS = 15.0  # for one request the server has accepted


def free_port() -> int:
    """Bind to port 0 on 127.0.0.1 and return an available ephemeral port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def isolated_env(root: Path, port: int | None = None) -> dict[str, str]:
    """Return a clean subprocess environment isolated to ``root``."""
    env = os.environ.copy()
    for key in (
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "AI_ALLOWED_EMAILS",
        "JOB_PIPELINE_WEB_HOST_AI",
        "DEV_AUTH_EMAIL",
        "JOB_PIPELINE_OWN_AI_KEY",
        "JOB_PIPELINE_OWN_AI_CAP",
        "JOB_PIPELINE_AI_MODELS",
        "JOB_PIPELINE_AI_LEDGER",
    ):
        env.pop(key, None)

    prefs_path = root / "prefs.yaml"
    if not prefs_path.exists():
        prefs_path.write_text("", encoding="utf-8")
    sources_path = root / "sources.yaml"
    if not sources_path.exists():
        sources_path.write_text("{}\n", encoding="utf-8")
    companies_path = root / "companies.md"
    if not companies_path.exists():
        companies_path.write_text("# Companies\n", encoding="utf-8")

    env.update(
        {
            "APP_ENV": "development",
            "APP_HOST": "127.0.0.1",
            "APP_PORT": str(port or free_port()),
            "AUTH_PROVIDER": "app",
            "SIGN_UP": "invite",
            "OWNER_EMAIL": OWNER_EMAIL,
            "JOB_PIPELINE_SECRET_KEY": Fernet.generate_key().decode("ascii"),
            "JOB_PIPELINE_DB": str(root / "jobs.db"),
            "JOB_PIPELINE_PROFILES": str(root / "profiles"),
            "JOB_PIPELINE_RUNS": str(root / "runs"),
            "JOB_PIPELINE_APPLICATIONS": str(root / "applications"),
            "JOB_PIPELINE_SOURCES": str(sources_path),
            "JOB_PIPELINE_COMPANIES": str(companies_path),
            "JOB_PIPELINE_PREFS": str(prefs_path),
            "JOB_PIPELINE_ONBOARDING": str(root / "onboarding"),
        }
    )
    return env


class ServerHandle:
    """Running ``job-pipeline ui --no-browser`` process bound to an isolated workspace."""

    def __init__(self, root: Path, port: int, env: dict[str, str]) -> None:
        self.root = root
        self.port = port
        self.env = env
        self.proc: subprocess.Popen[str] | None = None

    def command(self) -> list[str]:
        return [
            sys.executable,
            "-m",
            "job_pipeline.cli",
            "ui",
            "--no-browser",
            "--port",
            str(self.port),
        ]

    def start(self) -> None:
        self.proc = subprocess.Popen(
            self.command(),
            cwd=self.root,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + START_SECONDS
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                out, err = self.proc.communicate(timeout=2)
                raise RuntimeError(
                    f"ui server exited early ({self.proc.returncode}):\n{out}\n{err}"
                )
            try:
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=1.0)
                conn.connect()
                conn.sock.settimeout(ANSWER_SECONDS)
                conn.request("GET", "/signin")
                resp = conn.getresponse()
                resp.read()
                conn.close()
                if resp.status == 200:
                    return
            except OSError:
                time.sleep(0.1)
        self.stop()
        raise TimeoutError(f"ui server did not start on port {self.port}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.proc = None


class Client:
    """Stateful HTTP client tracking session cookie and CSRF token for one user."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.host = f"127.0.0.1:{port}"
        self.cookie: str = ""
        self.csrf_token: str = ""

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        include_csrf: bool = True,
        follow_redirects: bool = False,
    ) -> tuple[int, dict[str, str], Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        headers: dict[str, str] = {"Host": self.host}
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.cookie:
            headers["Cookie"] = f"jp_session={self.cookie}"
        if method in ("POST", "PUT", "PATCH", "DELETE") and include_csrf and self.csrf_token:
            headers["X-Job-Pipeline-Token"] = self.csrf_token

        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()

        if "set-cookie" in resp_headers:
            jar = SimpleCookie()
            jar.load(resp_headers["set-cookie"])
            if "jp_session" in jar:
                self.cookie = jar["jp_session"].value

        if follow_redirects and resp.status in (301, 302, 303, 307, 308):
            location = resp_headers.get("location", "")
            if location:
                return self.request("GET", location, follow_redirects=True)

        ctype = resp_headers.get("content-type", "")
        if ctype.startswith("application/json"):
            data: Any = json.loads(raw.decode("utf-8")) if raw else {}
        elif ctype.startswith(("text/", "application/javascript")):
            text = raw.decode("utf-8", errors="replace")
            match = re.search(r'<meta\s+name="job-pipeline-token"\s+content="([^"]+)"', text)
            if match:
                self.csrf_token = match.group(1)
            data = text
        else:
            data = raw
        return resp.status, resp_headers, data

    def get(self, path: str, *, follow_redirects: bool = False) -> tuple[int, dict[str, str], Any]:
        return self.request("GET", path, follow_redirects=follow_redirects)

    def post(
        self, path: str, body: Any = None, *, include_csrf: bool = True
    ) -> tuple[int, dict[str, str], Any]:
        return self.request("POST", path, body=body, include_csrf=include_csrf)

    def refresh_csrf(self, path: str = "/") -> None:
        status, _, _ = self.get(path)
        if status == 200 and self.csrf_token:
            return
        self.get("/signin")

    def sign_up_owner(
        self, email: str = OWNER_EMAIL, name: str = "Owner", password: str = DEFAULT_PASSWORD
    ) -> None:
        self.refresh_csrf("/signin")
        status, _, data = self.post(
            "/api/auth/signup",
            {"email": email, "name": name, "password": password},
        )
        assert status == 201, f"owner signup failed: {status} {data}"
        self.refresh_csrf("/")

    def invite(self, email: str) -> str:
        self.refresh_csrf("/")
        status, _, data = self.post("/api/users/invite", {"email": email})
        assert status == 200, f"invite failed: {status} {data}"
        return str(data["code"])

    def sign_up_invited(
        self, email: str, name: str, code: str, password: str = DEFAULT_PASSWORD
    ) -> None:
        self.refresh_csrf("/signin")
        status, _, data = self.post(
            "/api/auth/signup",
            {"email": email, "name": name, "password": password, "code": code},
        )
        assert status == 201, f"invited signup failed: {status} {data}"
        self.refresh_csrf("/")


@pytest.fixture
def app_server(tmp_path: Path):
    """Start an isolated UI server for one acceptance test."""
    port = free_port()
    env = isolated_env(tmp_path, port=port)
    srv = ServerHandle(tmp_path, port, env)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()
