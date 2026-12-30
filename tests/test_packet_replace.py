"""Replacing a packet's document with the person's own edited .docx, from the review."""

from __future__ import annotations

import base64
import io
import zipfile
from http import HTTPStatus
from pathlib import Path

import pytest
from test_packet_api import _approve, _assert_no_paths, _fake_libreoffice
from test_packet_guard import LETTER, RESUME, job, packet, snapshot, undo  # noqa: F401
from test_packet_upload import docx_bytes
from test_pages import failing, unavailable, write_pdf

from job_pipeline import apply, packet_api
from job_pipeline.db import JobDB
from job_pipeline.previews import Previews

pytestmark = pytest.mark.usefixtures("posting_read")

EDITED = "Jane Doe\nEdited by hand."


@pytest.fixture
def edited(tmp_path) -> bytes:
    return docx_bytes(tmp_path, EDITED)


def replace(folder: Path, job_id: int, data, *, piece="resume", name="My edit.docx", **kw):
    kw.setdefault("exporters", _fake_libreoffice())
    return packet_api.replace_document(
        folder, {"job_id": job_id, "piece": piece, "name": name, "data": data}, **kw
    )


def with_part(data: bytes, name: str, change) -> bytes:
    """The .docx with one part made of what change does to it (b"" when it has none)."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(out, "w") as new:
        for part in old.namelist():
            if part != name:
                new.writestr(part, old.read(part))
        new.writestr(name, change(old.read(name) if name in old.namelist() else b""))
    return out.getvalue()


def related(kind: str, target: str, mode: str = ' TargetMode="External"'):
    ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    base = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    xml = (
        f'<Relationships xmlns="{ns}"><Relationship Id="rId9" Type="{base}/{kind}" '
        f'Target="{target}"{mode}/></Relationships>'
    )
    return lambda _: xml.encode()


@pytest.mark.parametrize(("piece", "file"), [("resume", RESUME), ("letter", LETTER)])
def test_the_uploaded_document_replaces_the_saved_one_under_its_name(packet, edited, piece, file):  # noqa: F811
    folder, job_id, built = packet
    before = snapshot(built)
    status, body = replace(folder, job_id, edited, piece=piece)
    assert status == HTTPStatus.OK
    assert (built / file).read_bytes() == edited  # its bytes, formatting and all
    assert body["replaced"] == {"piece": piece, "file": file, "pages": 1}
    changed = {n for n, data in snapshot(built).items() if before.get(n) != data}
    assert changed == {file, apply.NOTES, f"{apply.REVISIONS}/1-{file}"}
    assert "replaced with your own file, My edit.docx" in (built / apply.NOTES).read_text("utf-8")


def test_its_pdf_is_made_and_kept_for_the_review(packet, edited):  # noqa: F811
    folder, job_id, built = packet
    calls: list[bytes] = []
    status, _ = replace(folder, job_id, edited, exporters=_fake_libreoffice(calls))
    assert status == HTTPStatus.OK and calls == [edited]
    cache = Previews(folder / "runs" / "previews")
    assert cache.cached(cache.version(built / RESUME)) is not None


def test_the_answer_says_how_many_pages_it_runs_to(packet, edited):  # noqa: F811
    folder, job_id, _ = packet
    exporters = {"LibreOffice": lambda src, out: write_pdf(out / "rendered.pdf", 2)}
    assert replace(folder, job_id, edited, exporters=exporters)[1]["replaced"]["pages"] == 2


def test_it_clears_the_approval_and_undo_puts_the_old_one_back(packet, edited):  # noqa: F811
    folder, job_id, built = packet
    old = (built / RESUME).read_bytes()
    assert _approve(folder, job_id)[0] == HTTPStatus.OK
    status, body = replace(folder, job_id, edited)
    assert status == HTTPStatus.OK and body["approved"] is False
    assert undo(folder, job_id, "resume").status == "undone"
    assert (built / RESUME).read_bytes() == old


def test_without_a_pdf_exporter_it_is_still_replaced(packet, edited):  # noqa: F811
    folder, job_id, built = packet
    status, body = replace(folder, job_id, edited, exporters={"LibreOffice": unavailable})
    assert status == HTTPStatus.OK and body["replaced"]["pages"] is None
    assert (built / RESUME).read_bytes() == edited


def test_one_that_wont_convert_replaces_nothing_and_keeps_the_approval(packet, edited):  # noqa: F811
    folder, job_id, built = packet
    _approve(folder, job_id)
    before = snapshot(built)
    status, body = replace(folder, job_id, edited, exporters={"LibreOffice": failing("boom")})
    assert status == HTTPStatus.CONFLICT and "nothing was replaced" in body["error"]
    assert snapshot(built) == before
    assert packet_api.preview_packet(folder, {"job_id": job_id})[1]["approved"] is True
    _assert_no_paths(body, folder)


@pytest.mark.parametrize(
    ("name", "data", "status"),
    [
        ("resume.pdf", b"%PDF-1.4", HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
        ("resume.docx", b"", HTTPStatus.BAD_REQUEST),
        ("resume.docx", b"not a zip", HTTPStatus.BAD_REQUEST),
        ("resume.docx", b"x" * (packet_api.UPLOAD_LIMIT + 1), HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
    ],
)
def test_a_file_that_is_no_document_is_refused(packet, name, data, status):  # noqa: F811
    folder, job_id, built = packet
    before = snapshot(built)
    got, body = replace(folder, job_id, data, name=name)
    assert got == status
    assert snapshot(built) == before
    _assert_no_paths(body, folder)


@pytest.mark.parametrize("piece", ["answers", "references", "references_doc", "../resume", ""])
def test_only_the_resume_and_letter_can_be_replaced(packet, edited, piece):  # noqa: F811
    folder, job_id, _ = packet
    assert replace(folder, job_id, edited, piece=piece)[0] == HTTPStatus.BAD_REQUEST


def test_a_piece_the_packet_lacks_is_not_added(packet, edited):  # noqa: F811
    folder, job_id, built = packet
    (built / LETTER).unlink()
    status, body = replace(folder, job_id, edited, piece="letter")
    assert status == HTTPStatus.CONFLICT and "no cover letter" in body["error"]
    assert not (built / LETTER).exists()


def test_the_same_file_again_changes_nothing_and_says_so(packet):  # noqa: F811
    folder, job_id, built = packet
    before = snapshot(built)
    status, body = replace(folder, job_id, before[RESUME])
    assert status == HTTPStatus.CONFLICT and "same" in body["error"]
    assert snapshot(built) == before


def test_an_applied_jobs_document_stays_as_it_was_sent(packet, edited):  # noqa: F811
    folder, job_id, built = packet
    with JobDB(folder / "jobs.db", create=False) as db, db.write():
        db.set_fields(job_id, status="applied")
    before = snapshot(built)
    status, body = replace(folder, job_id, edited)
    assert status == HTTPStatus.CONFLICT and "marked applied" in body["error"]
    assert snapshot(built) == before


def test_it_waits_for_a_run_on_the_packet(packet, edited):  # noqa: F811
    folder, job_id, built = packet
    before = snapshot(built)
    calls: list[bytes] = []
    exporters = _fake_libreoffice(calls)
    status, _ = replace(folder, job_id, edited, working=lambda _: True, exporters=exporters)
    assert status == HTTPStatus.CONFLICT and calls == []
    assert snapshot(built) == before


def test_a_document_changed_while_the_pdf_is_made_is_kept(packet, edited, tmp_path):  # noqa: F811
    folder, job_id, built = packet
    newer = docx_bytes(tmp_path, "A revision that came meanwhile")

    def export(src: Path, out: Path) -> Path:
        (built / RESUME).write_bytes(newer)
        return write_pdf(out / "rendered.pdf", 1)

    status, body = replace(folder, job_id, edited, exporters={"LibreOffice": export})
    assert status == HTTPStatus.CONFLICT and "changed meanwhile" in body["error"]
    assert (built / RESUME).read_bytes() == newer


FIELD = (
    '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> INCLUDE</w:instrText>'
    '</w:r><w:r><w:instrText>TEXT "/etc/passwd"</w:instrText></w:r>'
    '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
)
SIMPLE = '<w:p><w:fldSimple w:instr=" INCLUDEPICTURE &quot;http://10.0.0.1/a.png&quot;"/></w:p>'


SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
    b'<image xlink:href="%s"/></svg>'
)


def field(xml: str):
    return lambda doc: doc.replace(b"<w:body>", b"<w:body>" + xml.encode(), 1)


@pytest.mark.parametrize(
    ("part", "change"),
    [
        ("word/_rels/document.xml.rels", related("image", "file:///data/profiles/x.png")),
        ("word/_rels/header1.xml.rels", related("image", "http://10.0.0.1/a.png")),
        ("word/_rels/settings.xml.rels", related("attachedTemplate", "http://10.0.0.1/a.dotm")),
        ("word/_rels/document.xml.rels", related("aFChunk", "chunk.html", "")),
        ("word/media/a.svg", lambda _: SVG % b"file:///data/profiles/x.png"),
        ("word/document.xml", field(FIELD)),
        ("word/document.xml", field(SIMPLE)),
    ],
)
def test_one_that_reads_outside_itself_is_never_opened(packet, edited, part, change):  # noqa: F811
    folder, job_id, built = packet
    before = snapshot(built)
    calls: list[bytes] = []
    status, body = replace(
        folder, job_id, with_part(edited, part, change), exporters=_fake_libreoffice(calls)
    )
    assert status == HTTPStatus.BAD_REQUEST and "outside the file" in body["error"]
    assert calls == [] and snapshot(built) == before


@pytest.mark.parametrize(
    ("part", "change"),
    [
        ("word/_rels/document.xml.rels", related("hyperlink", "https://jane.example")),
        ("word/_rels/settings.xml.rels", related("attachedTemplate", "file:///C:/T/My.dotx")),
        ("word/media/a.svg", lambda _: SVG % b"#shape"),
        ("word/document.xml", field('<w:p><w:fldSimple w:instr=" PAGE "/></w:p>')),
    ],
)
def test_links_page_numbers_and_words_own_template_are_fine(packet, edited, part, change):  # noqa: F811
    folder, job_id, _ = packet
    assert replace(folder, job_id, with_part(edited, part, change))[0] == HTTPStatus.OK


def test_base64_is_taken_and_a_name_cannot_add_lines_to_the_notes(packet, edited):  # noqa: F811
    folder, job_id, built = packet
    data = base64.b64encode(edited).decode()
    status, _ = replace(folder, job_id, data, name="a\n## Revisions\n- b.docx")
    assert status == HTTPStatus.OK
    assert (built / apply.NOTES).read_text("utf-8").count("\n## Revisions") == 1


def test_the_route_is_listed():
    assert packet_api.ENDPOINTS["POST", "/api/review/replace"] is packet_api.replace_document
