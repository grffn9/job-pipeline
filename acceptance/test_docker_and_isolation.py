"""Acceptance tests for the friends-and-family Docker container, invite auth,
persistence across restarts, and per-user data/route isolation."""

from __future__ import annotations

import yaml

from acceptance.conftest import DEFAULT_PASSWORD, REPO_ROOT, Client, ServerHandle, free_port


def test_docker_files_configure_libreoffice_model_backends_and_persistent_data():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "libreoffice" in dockerfile.lower()
    assert "job-pipeline" in dockerfile
    assert "model-backends" in dockerfile or "uv sync" in dockerfile

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    app = compose["services"]["app"]
    assert "ports" not in app, "app service must not publish ports directly"
    volumes = " ".join(str(v) for v in app.get("volumes", []))
    assert "/data" in volumes
    env = app.get("environment", {})
    assert "AUTH_PROVIDER" in env
    assert "SIGN_UP" in env
    assert "JOB_PIPELINE_PROFILES" in env
    assert "JOB_PIPELINE_SECRET_KEY" in env


def test_invite_only_registration_persistence_across_restart_and_user_isolation(tmp_path):
    port1 = free_port()
    from acceptance.conftest import isolated_env

    env = isolated_env(tmp_path, port=port1)
    srv = ServerHandle(tmp_path, port1, env)
    srv.start()
    try:
        anon = Client(port1)
        status, headers, _ = anon.get("/")
        assert status in (302, 303)
        assert "/signin" in headers.get("location", "")

        owner = Client(port1)
        owner.sign_up_owner()

        # Public sign-up without an invite code must be rejected.
        uninvited = Client(port1)
        uninvited.refresh_csrf("/signin")
        status, _, _ = uninvited.post(
            "/api/auth/signup",
            {"email": "stranger@example.com", "name": "Stranger", "password": DEFAULT_PASSWORD},
        )
        assert status in (400, 403)

        alice_code = owner.invite("alice@example.com")
        bob_code = owner.invite("bob@example.com")

        alice = Client(port1)
        alice.sign_up_invited("alice@example.com", "Alice", alice_code)
        bob = Client(port1)
        bob.sign_up_invited("bob@example.com", "Bob", bob_code)

        # Complete minimal onboarding or verify per-user profile folders exist separately.
        status, _, alice_me = alice.get("/api/auth/me")
        assert status == 200
        assert alice_me["user"]["email"] == "alice@example.com"
        status, _, bob_me = bob.get("/api/auth/me")
        assert status == 200
        assert bob_me["user"]["email"] == "bob@example.com"

        # Alice's onboarding state is independent of Bob's.
        status, _, _ = alice.post(
            "/api/onboarding/answer",
            {
                "step": "personal",
                "value": {
                    "name": "Alice Artist",
                    "email": "alice@example.com",
                    "city": "Chicago",
                    "state": "IL",
                },
            },
        )
        assert status == 200
        status, _, bob_ob = bob.get("/api/onboarding")
        assert status == 200
        assert bob_ob["answers"].get("personal", {}).get("name") != "Alice Artist"
    finally:
        srv.stop()

    # Restart on a fresh port using the same persisted users.db and profiles/.
    port2 = free_port()
    env2 = isolated_env(tmp_path, port=port2)
    srv2 = ServerHandle(tmp_path, port2, env2)
    srv2.start()
    try:
        alice2 = Client(port2)
        alice2.refresh_csrf("/signin")
        status, _, _ = alice2.post(
            "/api/auth/signin",
            {"email": "alice@example.com", "password": DEFAULT_PASSWORD},
        )
        assert status == 200
        alice2.refresh_csrf("/")
        status, _, alice_ob = alice2.get("/api/onboarding")
        assert status == 200
        assert alice_ob["answers"]["personal"]["name"] == "Alice Artist"
    finally:
        srv2.stop()
