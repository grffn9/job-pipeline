"""The in-page packet writes (packet_api) beside `apply`: they refuse while a run is on the
packet, and keep what they replace for Undo last change."""

from __future__ import annotations

import json
from http import HTTPStatus
from pathlib import Path

import pytest
from test_packet_api import GENERATED_REPLY, REVISED_ANSWERS_REPLY, FakeAI, _setup_user

from job_pipeline import apply, packet_api
from job_pipeline.db import JobDB

pytestmark = pytest.mark.usefixtures("posting_read")

RESUME = "Jane_Doe_Resume.docx"
LETTER = "Jane_Doe_Cover_Letter.docx"
REPLY = json.dumps(
    {
        "resume": "Jane Doe\nStaff Engineer",
        "cover_letter": "Dear Acme,\nA second letter.",
        "answers": [{"number": 1, "question": "Why now?", "answer": "A second answer."}],
    }
)


@pytest.fixture
def packet(tmp_path):
    """(account folder, job id, packet folder) of a job with a resume, letter and answers."""
    folder, job_id = _setup_user(tmp_path, "alice")
    status, _ = packet_api.generate_packet(folder, {"job_id": job_id}, ai=FakeAI(GENERATED_REPLY))
    assert status == HTTPStatus.OK
    return folder, job_id, next((folder / "applications").iterdir())


def snapshot(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes()
            for p in folder.rglob("*") if p.is_file()}  # fmt: skip


def job(folder: Path, job_id: int) -> dict:
    with JobDB(folder / "jobs.db", create=False) as db:
        return db.get(job_id)


def undo(folder: Path, job_id: int, piece: str) -> apply.Outcome:
    return apply.undo(job(folder, job_id), piece, applications=folder / "applications")


def upload(folder: Path) -> str:
    status, body = packet_api.upload_resume(folder, {"name": "cv.txt", "data": b"Jane Doe"})
    assert status == HTTPStatus.CREATED
    return body["upload_id"]


def write(route: str, folder: Path, job_id: int, ai, **kw):
    """One of the four writing routes, asked to change the packet."""
    handler, extra = {
        "generate": (packet_api.generate_packet, {}),
        "tailor": (packet_api.tailor_packet, {}),
        "revise": (packet_api.revise_packet, {"piece": "resume", "notes": "Shorter"}),
        "questions": (packet_api.answer_questions, {"questions": ["Why now?"]}),
    }[route]
    if route == "tailor":
        extra = {"upload_id": upload(folder)}
    return handler(folder, {"job_id": job_id, **extra}, ai=ai, **kw)


ROUTES = ("generate", "tailor", "revise", "questions")


@pytest.mark.parametrize("route", ROUTES)
def test_a_held_lock_refuses_the_write_before_any_ai_call(packet, route):
    folder, job_id, packet_dir = packet
    (packet_dir / apply.LOCK).touch()
    before, ai = snapshot(packet_dir), FakeAI(REPLY)
    status, body = write(route, folder, job_id, ai)
    assert status == HTTPStatus.CONFLICT and "working on" in body["error"]
    assert ai.calls == [] and snapshot(packet_dir) == before  # the run's lock is left too


@pytest.mark.parametrize("route", ROUTES)
def test_with_no_posting_to_read_nothing_is_asked_or_written(packet, route):
    folder, job_id, packet_dir = packet
    before = snapshot(packet_dir)

    def fails(row):
        raise OSError("the board is down")

    for read in (lambda row: "", fails):
        ai = FakeAI(REPLY)
        status, body = write(route, folder, job_id, ai, read_posting=read)
        assert status == HTTPStatus.CONFLICT and body["code"] == packet_api.POSTING_MISSING
        assert "posting couldn't be read" in body["error"] and "board is down" not in body["error"]
        assert ai.calls == [] and snapshot(packet_dir) == before


@pytest.mark.parametrize("route", ROUTES)
def test_a_link_in_place_of_the_saved_posting_is_not_followed(packet, tmp_path, route):
    folder, job_id, packet_dir = packet
    (tmp_path / "secret.md").write_text("Another account's file", encoding="utf-8")
    try:
        (packet_dir / apply.DESCRIPTION).symlink_to(tmp_path / "secret.md")
    except OSError:
        pytest.skip("no symlinks here")
    ai = FakeAI(REPLY)
    write(route, folder, job_id, ai, read_posting=lambda row: "Read again.")
    (asked,) = ai.calls
    assert "Another account's file" not in asked["prompt"] and "Read again." in asked["prompt"]


@pytest.mark.parametrize("route", ROUTES)
def test_a_queued_run_refuses_the_write_before_any_ai_call(packet, route):
    folder, job_id, packet_dir = packet
    before, ai = snapshot(packet_dir), FakeAI(REPLY)
    status, _ = write(route, folder, job_id, ai, working=lambda id_: id_ == job_id)
    assert status == HTTPStatus.CONFLICT
    assert ai.calls == [] and snapshot(packet_dir) == before


@pytest.mark.parametrize("during", ["lock", "queued", "finished"])
@pytest.mark.parametrize("route", ROUTES)
def test_a_run_that_starts_during_the_ai_call_refuses_the_write(packet, route, during):
    folder, job_id, packet_dir = packet
    assert packet_api.approve_packet(folder, {"job_id": job_id})[0] == HTTPStatus.OK
    seen: dict = {}

    def ai(prompt, web=False, task=None):
        assert not (packet_dir / apply.LOCK).exists()  # never held while the AI answers
        if during == "lock":
            (packet_dir / apply.LOCK).touch()
        elif during == "queued":
            seen["queued"] = True
        else:  # it came and went: what it wrote is not what this reply was based on
            (packet_dir / RESUME).write_bytes(b"the run's resume")
            (packet_dir / apply.ANSWERS).write_text("## 1. Why?\n\nThe run's.\n", "utf-8")
        seen["files"] = snapshot(packet_dir)
        return REPLY

    approvals = snapshot(folder / "runs" / "previews" / "approvals")
    status, _ = write(route, folder, job_id, ai, working=lambda _: "queued" in seen)
    assert status == HTTPStatus.CONFLICT
    assert snapshot(packet_dir) == seen["files"]
    assert snapshot(folder / "runs" / "previews" / "approvals") == approvals


def test_a_refused_first_packet_leaves_no_folder(tmp_path):
    folder, job_id = _setup_user(tmp_path, "alice")
    queued = []
    status, _ = packet_api.generate_packet(
        folder,
        {"job_id": job_id},
        ai=lambda *a, **kw: queued.append(1) or REPLY,
        working=lambda _: bool(queued),
    )
    assert status == HTTPStatus.CONFLICT
    assert list((folder / "applications").iterdir()) == []
    assert not job(folder, job_id)["packet"]


@pytest.mark.parametrize("held", ["lock", "queued"])
def test_approve_waits_for_a_run_on_the_packet(packet, held):
    folder, job_id, packet_dir = packet
    if held == "lock":
        (packet_dir / apply.LOCK).touch()
    status, _ = packet_api.approve_packet(
        folder, {"job_id": job_id}, working=lambda _: held == "queued"
    )
    assert status == HTTPStatus.CONFLICT
    assert packet_api.preview_packet(folder, {"job_id": job_id})[1]["approved"] is False


@pytest.mark.parametrize(
    ("route", "pieces"),
    [
        ("generate", {"resume": RESUME, "letter": LETTER, "answers": apply.ANSWERS}),
        ("tailor", {"resume": RESUME, "letter": LETTER, "answers": apply.ANSWERS}),
        ("revise", {"resume": RESUME}),
        ("questions", {"answers": apply.ANSWERS}),
    ],
)
def test_undo_brings_back_each_piece_a_write_replaced(packet, route, pieces):
    folder, job_id, packet_dir = packet
    before = snapshot(packet_dir)
    assert write(route, folder, job_id, FakeAI(REPLY))[0] == HTTPStatus.OK
    assert not (packet_dir / apply.LOCK).exists()
    for piece, file in pieces.items():
        assert (packet_dir / file).read_bytes() != before[file]
        assert undo(folder, job_id, piece).status == "undone"
    after = snapshot(packet_dir)
    assert {f: after[f] for f in before} == before
    assert not (packet_dir / apply.REVISIONS).exists()


def test_undo_brings_back_revised_answers(packet):
    folder, job_id, packet_dir = packet
    before = (packet_dir / apply.ANSWERS).read_bytes()
    status, _ = packet_api.revise_packet(
        folder, {"job_id": job_id, "piece": "answers", "notes": "Shorter"},
        ai=FakeAI(REVISED_ANSWERS_REPLY),
    )  # fmt: skip
    assert status == HTTPStatus.OK
    assert undo(folder, job_id, "answers").status == "undone"
    assert (packet_dir / apply.ANSWERS).read_bytes() == before


def test_generate_keeps_the_pieces_its_reply_leaves_out(packet):
    folder, job_id, packet_dir = packet
    before = snapshot(packet_dir)
    status, _ = packet_api.generate_packet(
        folder, {"job_id": job_id}, ai=FakeAI(json.dumps({"resume": "Jane Doe"}))
    )
    assert status == HTTPStatus.OK
    for file in (LETTER, apply.ANSWERS):
        assert (packet_dir / file).read_bytes() == before[file]


def test_undo_brings_back_pieces_generate_was_told_to_leave_out(packet):
    folder, job_id, packet_dir = packet
    before = snapshot(packet_dir)
    status, body = packet_api.generate_packet(
        folder, {"job_id": job_id, "include_letter": False, "questions": []}, ai=FakeAI(REPLY)
    )
    assert status == HTTPStatus.OK
    assert [d["kind"] for d in body["documents"]] == ["resume"]
    assert body["answers"]["present"] is False
    for piece, file in (("letter", LETTER), ("answers", apply.ANSWERS)):
        out = undo(folder, job_id, piece)
        assert (out.status, out.files) == ("undone", [file])
        assert (packet_dir / file).read_bytes() == before[file]


@pytest.mark.parametrize("route", ["generate", "tailor"])
@pytest.mark.parametrize("when", ["before", "during"])
def test_generate_leaves_an_applied_jobs_packet_alone(packet, route, when):
    folder, job_id, packet_dir = packet
    before = snapshot(packet_dir)

    def apply_to_it():
        with JobDB(folder / "jobs.db", create=False) as db, db.write():
            db.set_fields(job_id, status="applied")

    def ai(prompt, web=False, task=None):
        assert when == "during", "refused before the AI is asked"
        apply_to_it()
        return REPLY

    if when == "before":
        apply_to_it()
    status, body = write(route, folder, job_id, ai)
    assert status == HTTPStatus.CONFLICT and "applied" in body["error"]
    assert snapshot(packet_dir) == before
    assert job(folder, job_id)["status"] == "applied"


def test_an_applied_job_with_no_packet_can_still_get_one(tmp_path):
    folder, job_id = _setup_user(tmp_path, "alice")
    with JobDB(folder / "jobs.db", create=False) as db, db.write():
        db.set_fields(job_id, status="applied")
    assert write("generate", folder, job_id, FakeAI(REPLY))[0] == HTTPStatus.OK
    assert job(folder, job_id)["status"] == "applied"


def test_a_write_that_fails_midway_puts_every_piece_back(packet, monkeypatch):
    folder, job_id, packet_dir = packet
    before, real = snapshot(packet_dir), packet_api._write_docx

    def fail_on_the_letter(path, text):
        if path.name == LETTER:
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(packet_api, "_write_docx", fail_on_the_letter)
    status, _ = write("generate", folder, job_id, FakeAI(REPLY))
    assert status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert snapshot(packet_dir) == before
