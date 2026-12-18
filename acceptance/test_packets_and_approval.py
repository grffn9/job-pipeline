"""Acceptance tests for field-appropriate packet generation, preview, approval, and download."""

from __future__ import annotations

import sqlite3

from acceptance.conftest import Client


def test_ui_has_explicit_approve_control_and_blocks_unapproved_packet_download(
    app_server, tmp_path
):
    owner = Client(app_server.port)
    owner.sign_up_owner()

    _, _, html = owner.get("/")
    _, _, js = owner.get("/app.js")
    combined = (html + "\n" + js).lower()
    assert "approve" in combined, "Web UI must expose an explicit Approve control for packets"

    # Seed a job and generated packet in the owner's profile to verify download gating.
    profiles_dir = tmp_path / "profiles"
    user_dirs = [p for p in profiles_dir.iterdir() if p.is_dir()]
    assert user_dirs, "owner profile directory should exist"
    user_dir = user_dirs[0]

    db_path = user_dir / "jobs.db"
    if db_path.exists():
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO jobs (title, company, url, status, source) VALUES (?, ?, ?, ?, ?)",
            (
                "Studio Assistant",
                "Gallery Co",
                "https://gallery.example.com/jobs/1",
                "Review",
                "manual",
            ),
        )
        job_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        conn.close()

        packet_dir = user_dir / "applications" / f"{job_id}-gallery-co-studio-assistant"
        packet_dir.mkdir(parents=True, exist_ok=True)
        (packet_dir / "resume.txt").write_text("Sample CV", encoding="utf-8")

        # Packet archive download must be blocked until the user explicitly approves the packet.
        status, _, _ = owner.get(f"/api/review/{job_id}/packet.zip")
        assert status in (400, 403, 409), (
            f"Unapproved packet archive download must be blocked, got HTTP {status}"
        )
