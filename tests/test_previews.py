"""previews: the review's PDF of each packet .docx, rendered outside the agent and cached per
file version. No test runs LibreOffice or Word: the exporters are fakes."""

import json
import os
import shutil
import threading
import time
import zipfile
from pathlib import Path

import pytest
from test_docx_page import docx as make_docx
from test_docx_page import item, margin_xml, numbering, para, rels
from test_docx_page import package as make_package
from test_pages import failing, unavailable, write_pdf

from job_pipeline import pages, previews


def counting(calls: list, count: int = 1, wait: threading.Event | None = None):
    def export(src: Path, out: Path) -> Path:
        calls.append(src.read_bytes())
        if wait is not None:
            wait.wait(5)
        return write_pdf(out / "rendered.pdf", count)

    return export


def packet_docx(tmp_path: Path, data: bytes = b"PK version 1") -> Path:
    path = tmp_path / "applications" / "4_Acme_AI" / "4_Acme_AI_Resume.docx"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_a_docx_renders_once_per_version(tmp_path):
    calls = []
    cache = previews.Previews(tmp_path / "previews", {"Fake": counting(calls, 2)})
    src = packet_docx(tmp_path)
    first = cache.pdf(src)
    assert pages.pdf_pages(first) == 2
    assert cache.pdf(src) == first  # reopening the review renders nothing again
    assert calls == [b"PK version 1"]


def test_a_changed_docx_renders_again(tmp_path):
    calls = []
    cache = previews.Previews(tmp_path / "previews", {"Fake": counting(calls)})
    src = packet_docx(tmp_path)
    first = cache.pdf(src)
    src.write_bytes(b"PK version 2")  # a revision rewrote it
    second = cache.pdf(src)
    assert second != first
    assert calls == [b"PK version 1", b"PK version 2"]


def test_rendering_writes_nothing_into_the_packet_folder(tmp_path):
    cache = previews.Previews(tmp_path / "previews", {"Fake": counting([])})
    src = packet_docx(tmp_path)
    pdf = cache.pdf(src)
    assert src.parent not in pdf.parents
    assert [p.name for p in src.parent.iterdir()] == ["4_Acme_AI_Resume.docx"]


def test_a_render_that_fails_is_not_cached(tmp_path):
    folder = tmp_path / "previews"
    src = packet_docx(tmp_path)
    with pytest.raises(pages.Unavailable):
        previews.Previews(folder, {"Missing": unavailable}).pdf(src)
    with pytest.raises(pages.ExportError, match="crashed"):
        previews.Previews(folder, {"Broken": failing("crashed")}).pdf(src)
    assert not list(folder.glob("*.pdf"))
    calls = []
    assert pages.pdf_pages(previews.Previews(folder, {"Fake": counting(calls)}).pdf(src)) == 1
    assert len(calls) == 1


def test_available_says_whether_an_exporter_is_installed(tmp_path):
    assert previews.Previews(tmp_path, {"Fake": counting([])}).available() is True
    assert previews.Previews(tmp_path, {}).available() is False
    assert previews.Previews(tmp_path).available() is False  # conftest leaves no real one


def test_old_previews_are_dropped_when_a_new_one_is_rendered(tmp_path):
    cache = previews.Previews(tmp_path / "previews", {"Fake": counting([])})
    src = packet_docx(tmp_path)
    kept = cache.pdf(src)
    stale = tmp_path / "previews" / "stale.pdf"
    write_pdf(stale, 1)
    old = time.time() - (previews.KEEP_DAYS + 1) * 86400
    os.utime(stale, (old, old))
    os.utime(kept, (old, old))
    assert cache.pdf(src) == kept  # reused: it counts as fresh again
    src.write_bytes(b"PK version 2")
    cache.pdf(src)
    assert kept.is_file() and not stale.exists()


def test_two_reviews_opened_at_once_render_the_file_once(tmp_path):
    calls, wait = [], threading.Event()
    cache = previews.Previews(tmp_path / "previews", {"Fake": counting(calls, wait=wait)})
    src = packet_docx(tmp_path)
    got = []
    threads = [threading.Thread(target=lambda: got.append(cache.pdf(src))) for _ in range(2)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    wait.set()
    for t in threads:
        t.join(5)
    assert len(calls) == 1 and len(got) == 2 and got[0] == got[1]


# --- per-packet approval, archive gating, revision invalidation, and structured previews ---


def _build_packet(tmp_path: Path) -> Path:
    packet = tmp_path / "profiles" / "acct-123" / "applications" / "4_Acme_AI"
    packet.mkdir(parents=True, exist_ok=True)
    make_docx(packet, para("Jane Doe Resume"), name="4_Acme_AI_Resume.docx")
    make_docx(packet, para("Dear Hiring Team"), name="4_Acme_AI_Cover_Letter.docx")
    (packet / "answers.md").write_text(
        "## 1. Why Acme?\n"
        "Help text: 200 words max\n\n"
        "```text\nI love building reliable AI systems.\n```\n\n"
        "Length: 6 words\n",
        encoding="utf-8",
    )
    return packet


def test_approval_persists_under_profile_and_gates_archive_export(tmp_path):
    profile_previews = tmp_path / "profiles" / "acct-123" / "runs" / "previews"
    packet = _build_packet(tmp_path)
    cache = previews.Previews(profile_previews, {"Fake": counting([])})

    assert cache.is_approved(packet) is False
    with pytest.raises(previews.ApprovalRequired):
        cache.build_archive(packet)

    state = cache.approve(packet, approved_by="jane@example.com", note="Looks good")
    assert state["approved"] is True
    assert state["approved_by"] == "jane@example.com"
    # Persisted under profiles/<key>/ and never inside the packet folder
    assert list(cache.approvals_dir.glob("*.json"))
    assert "profiles" in cache.approvals_dir.parts
    assert not any(p.suffix == ".json" for p in packet.iterdir())

    # Reloaded instance sees persisted approval and allows archive export
    reloaded = previews.Previews(profile_previews, {"Fake": counting([])})
    assert reloaded.is_approved(packet) is True
    archive = reloaded.export_archive(packet)
    assert archive.is_file()
    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
    assert names == {
        "4_Acme_AI_Resume.docx",
        "4_Acme_AI_Resume.pdf",
        "4_Acme_AI_Cover_Letter.docx",
        "4_Acme_AI_Cover_Letter.pdf",
        "answers.md",
    }


def test_approval_clears_when_documents_or_answers_are_revised(tmp_path):
    profile_previews = tmp_path / "profiles" / "acct-123" / "runs" / "previews"
    packet = _build_packet(tmp_path)
    cache = previews.Previews(profile_previews, {"Fake": counting([])})

    cache.approve(packet)
    assert cache.is_approved(packet) is True

    # Revising a document on disk automatically clears approval
    make_docx(packet, para("Jane Doe Resume v2"), name="4_Acme_AI_Resume.docx")
    assert cache.is_approved(packet) is False
    assert cache.approval(packet)["cleared_reason"] == "revised"
    with pytest.raises(previews.ApprovalRequired):
        cache.build_archive(packet)

    # Re-approve, then revise answers.md on disk -> clears approval
    cache.approve(packet)
    assert cache.is_approved(packet) is True
    (packet / "answers.md").write_text("## 1. Why Acme?\n```\nUpdated.\n```\n", encoding="utf-8")
    assert cache.is_approved(packet) is False

    # Re-approve, then explicit clear_approval -> clears approval
    cache.approve(packet)
    cleared = cache.clear_approval(packet, reason="user_edit")
    assert cleared["approved"] is False
    assert cleared["cleared_reason"] == "user_edit"
    assert cache.is_approved(packet) is False


def test_export_rejects_a_packet_revised_while_pdfs_render(tmp_path):
    packet = _build_packet(tmp_path)
    answers = packet / "answers.md"
    original = answers.read_bytes()

    def change_answers(src: Path, out: Path) -> Path:
        answers.write_text("An unapproved new answer", encoding="utf-8")
        return write_pdf(out / "rendered.pdf", 1)

    cache = previews.Previews(tmp_path / "previews", {"Fake": change_answers})
    cache.approve(packet)
    dest = tmp_path / "packet.zip"
    with pytest.raises(previews.ApprovalRequired, match="changed during export"):
        cache.build_archive(packet, dest)
    assert not dest.exists()
    assert cache.is_approved(packet) is False
    assert original != answers.read_bytes()


def test_deleting_an_approved_packet_clears_approval_and_blocks_export(tmp_path):
    packet = _build_packet(tmp_path)
    cache = previews.Previews(tmp_path / "previews", {})
    cache.approve(packet)
    shutil.rmtree(packet)

    assert cache.approval(packet)["approved"] is False
    assert cache.approval(packet)["cleared_reason"] == "revised"
    with pytest.raises(previews.ApprovalRequired):
        cache.build_archive(packet, include_pdfs=False)
    assert not list((tmp_path / "previews" / "archives").glob("*.zip"))


def test_structured_preview_returns_docs_answers_and_safe_job_metadata(tmp_path):
    profile_previews = tmp_path / "profiles" / "acct-123" / "runs" / "previews"
    packet = _build_packet(tmp_path)
    cache = previews.Previews(profile_previews, {"Fake": counting([])})

    job = {
        "id": 4,
        "title": "AI Engineer\x00\x1b[31m",
        "company": r"Acme AI (C:\Users\secret\repo\file.txt)",
        "url": "javascript:alert(1)",
        "notes": "From /srv/app/profiles/acct-123/notes.md",
    }
    data = cache.preview(packet, job=job, include_pdf=True)

    assert data["packet"] == "4_Acme_AI"
    assert data["approved"] is False
    assert data["job"]["id"] == 4
    assert data["job"]["title"] == "AI Engineer[31m"
    assert "C:\\Users\\secret" not in data["job"]["company"]
    assert "file.txt" in data["job"]["company"]
    assert data["job"]["url"] == ""
    assert "/srv/app" not in data["job"]["notes"]

    docs = {d["kind"]: d for d in data["documents"]}
    assert set(docs) == {"resume", "letter"}
    assert "Jane Doe Resume" in docs["resume"]["text"]
    assert docs["resume"]["layout"]["page"]["width"] == 612
    assert docs["resume"]["pdf"] is not None

    ans = data["answers"]
    assert ans["present"] is True
    assert len(ans["items"]) == 1
    assert ans["items"][0]["number"] == 1
    assert ans["items"][0]["question"] == "Why Acme?"
    assert ans["items"][0]["help_text"] == "200 words max"
    assert ans["items"][0]["answer"] == "I love building reliable AI systems."
    assert ans["items"][0]["length"] == "6 words"


def test_answers_are_shown_with_the_paths_they_were_written_with(tmp_path):
    packet = _build_packet(tmp_path)
    question = "Why move /v1/users/list?"
    help_text = "See /docs/api/users"
    draft = (
        "I moved it from /v1/users/list to /v2/users/list.\n"
        "Its config went from C:\\Users\\Ada Lovelace\\app.toml to /etc/app/app.toml.\n"
        "<b>Plain</b> text"
    )
    written = (
        f"## 1. {question}\nHelp text: {help_text}\n\n```text\n{draft}\n```\n\nLength: 17 words\n"
    )
    (packet / "answers.md").write_text(
        written.replace("I moved", "I\x00 \x1bmoved"), encoding="utf-8"
    )
    job = {"title": "AI Engineer", "notes": "From /srv/app/profiles/acct-123/notes.md"}

    data = previews.Previews(tmp_path / "previews", {}).preview(packet, job=job)

    assert data["answers"]["text"] == written  # as answers.md has it, less control characters
    [item] = data["answers"]["items"]
    assert (item["question"], item["help_text"], item["answer"]) == (question, help_text, draft)
    assert data["job"]["notes"] == "From notes.md"


def test_a_documents_text_is_shown_with_the_paths_it_was_written_with(tmp_path):
    packet = tmp_path / "packet"
    packet.mkdir()
    moved = "Moved /v1/users/list to https://api.example.com/v2/users/list"
    config = "Kept its config in C:\\Users\\Ada Lovelace\\app.toml and /etc/app/app.toml"
    markup = "&lt;b&gt;Plain&lt;/b&gt; text"
    table = f"<w:tbl><w:tr><w:tc>{para('Owned /srv/app/api')}</w:tc></w:tr></w:tbl>"
    body = para(moved.replace("Moved", "Mo\x7fved")) + para(config) + para(markup) + table
    make_docx(packet, body, name="Resume.docx")
    job = {"title": "AI Engineer", "notes": "From /srv/app/profiles/acct-123/notes.md"}
    cache = previews.Previews(tmp_path / "previews", {})
    cache.approve(packet, note="Read /srv/app/profiles/acct-123/notes.md")

    data = cache.preview(packet, job=job)

    [document] = data["documents"]
    assert document["text"].splitlines() == [
        moved,
        config,
        "<b>Plain</b> text",
        "Owned /srv/app/api",
    ]
    # what isn't the document's own words still has server paths cut
    assert data["job"]["notes"] == "From notes.md"
    assert data["approval"]["note"] == "Read notes.md"


def test_parse_answers_closes_a_fence_only_on_one_as_long_as_it_opened_with():
    text = (
        "## 1. Code?\n\n````text\nBefore\n```python\nrun()\n```\n## 9. not a question\nAfter\n"
        "`````\n\nLength: 5 words\n\n## 2. Next?\n\n```text\n```sh\nls\n```\n"
    )
    first, second = previews.parse_answers(text)
    assert first["answer"] == "Before\n```python\nrun()\n```\n## 9. not a question\nAfter"
    assert first["length"] == "5 words"
    assert (second["number"], second["answer"]) == (2, "```sh\nls")


def test_a_draft_cut_short_by_its_own_code_block_does_not_hide_the_next_question():
    # as answers.md was written before its fence grew past the draft's own
    text = (
        "## 1. Code?\n\n```text\nBefore\n```python\nrun()\n```\nAfter\n```\n\nLength: 5 words\n\n"
        "## 2. Next?\n\n```text\nHere.\n```\n"
    )
    assert [i["answer"] for i in previews.parse_answers(text)] == [
        "Before\n```python\nrun()",
        "Here.",
    ]


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Ann_McVey_Cover_Letter.docx", "letter"),
        ("Ann_McVey_Resume.docx", "resume"),
        ("Ann_McVey_Notes.docx", "document"),
        ("Ann_McVey_CV.docx", "resume"),
        ("cv.docx", "resume"),
        ("AnnMcVeyCV.docx", "resume"),
    ],
)
def test_a_surname_containing_cv_does_not_change_a_documents_kind(tmp_path, name, kind):
    make_docx(tmp_path, para("Hello"), name=name)
    data = previews.Previews(tmp_path / "previews", {}).preview(tmp_path)
    assert [(d["name"], d["kind"]) for d in data["documents"]] == [(name, kind)]


def test_malformed_url_does_not_hide_document_and_answer_previews(tmp_path):
    packet = _build_packet(tmp_path)
    cache = previews.Previews(tmp_path / "previews", {})

    data = cache.preview(packet, job={"url": "https://[broken", "title": "AI Engineer"})

    assert data["job"] == {"url": "", "title": "AI Engineer"}
    assert len(data["documents"]) == 2
    assert data["answers"]["items"][0]["question"] == "Why Acme?"


def test_digest_has_unambiguous_file_boundaries():
    one = {"a.docx": b"X\0answers.md\0Y"}
    two = {"a.docx": b"X", "answers.md": b"Y"}
    assert previews._content_digest(one) != previews._content_digest(two)


def test_relative_string_packet_has_the_same_approval_key_as_a_path(tmp_path, monkeypatch):
    packet = _build_packet(tmp_path)
    monkeypatch.chdir(tmp_path)
    relative = str(packet.relative_to(tmp_path))
    cache = previews.Previews(tmp_path / "previews", {})

    cache.approve(relative)
    assert cache.is_approved(Path(relative)) is True
    archive = cache.build_archive(relative, include_pdfs=False)
    with zipfile.ZipFile(archive) as zf:
        assert "answers.md" in zf.namelist()


def test_preview_clears_approval_when_answers_change_during_render(tmp_path):
    packet = _build_packet(tmp_path)
    answers = packet / "answers.md"

    def revise(src: Path, out: Path) -> Path:
        answers.write_text("## 1. New question\n```\nNew answer\n```", encoding="utf-8")
        return write_pdf(out / "rendered.pdf", 1)

    cache = previews.Previews(tmp_path / "previews", {"Fake": revise})
    cache.approve(packet)
    data = cache.preview(packet, include_pdf=True)

    assert data["answers"]["items"][0]["answer"] == "New answer"
    assert data["approved"] is False
    assert data["approval"]["approved"] is False


def test_the_previews_digest_is_of_the_bytes_it_showed(tmp_path):
    packet = _build_packet(tmp_path)
    resume = next(p for p in sorted(packet.glob("*.docx")))
    first = resume.read_bytes()

    def rebuild(src: Path, out: Path) -> Path:
        resume.write_bytes(b"replaced while its preview was being made")
        return write_pdf(out / "rendered.pdf", 1)

    cache = previews.Previews(tmp_path / "previews", {"Fake": rebuild})
    data = cache.preview(packet, include_pdf=True)
    assert data["documents"][0]["text"]  # the version read before the change
    with pytest.raises(previews.PacketChanged):
        cache.approve(packet, shown=data["digest"])
    assert cache.is_approved(packet) is False
    resume.write_bytes(first)
    assert cache.approve(packet, shown=data["digest"])["approved"] is True


def test_preview_text_preserves_tabs_and_line_breaks_without_layout(tmp_path):
    packet = tmp_path / "packet"
    packet.mkdir()
    body = (
        "<w:p><w:r><w:t>Engineer</w:t><w:tab/><w:t>2025</w:t><w:br/><w:t>New line</w:t></w:r></w:p>"
    )
    make_docx(packet, body, name="Resume.docx")
    data = previews.Previews(tmp_path / "previews", {}).preview(packet, include_layout=False)
    assert data["documents"][0]["layout"] is None
    assert data["documents"][0]["text"] == "Engineer\t2025\nNew line"


def test_concurrent_archive_builds_use_distinct_staging_files(tmp_path, monkeypatch):
    packet = _build_packet(tmp_path)
    cache = previews.Previews(tmp_path / "previews", {})
    cache.approve(packet)
    dest = tmp_path / "packet.zip"
    barrier = threading.Barrier(2)
    staged = []
    errors = []
    real_zip = zipfile.ZipFile

    def watched_zip(file, *args, **kwargs):
        if str(file).endswith(".part") and args and args[0] == "w":
            staged.append(Path(file))
            barrier.wait(5)
        return real_zip(file, *args, **kwargs)

    monkeypatch.setattr(zipfile, "ZipFile", watched_zip)

    def build():
        try:
            cache.build_archive(packet, dest, include_pdfs=False)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=build) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert not errors
    assert len(staged) == 2 and staged[0] != staged[1]
    with real_zip(dest) as zf:
        assert "answers.md" in zf.namelist()


def test_concurrent_approval_updates_use_distinct_staging_files(tmp_path, monkeypatch):
    packet = _build_packet(tmp_path)
    cache = previews.Previews(tmp_path / "previews", {})
    barrier = threading.Barrier(2)
    staged = []
    errors = []
    real_write = Path.write_text

    def watched_write(path, *args, **kwargs):
        result = real_write(path, *args, **kwargs)
        if path.name.endswith(".part"):
            staged.append(path)
            barrier.wait(5)
        return result

    monkeypatch.setattr(Path, "write_text", watched_write)

    def approve(name):
        try:
            cache.approve(packet, approved_by=name)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=approve, args=(name,)) for name in ("A", "B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert not errors
    assert len(staged) == 2 and staged[0] != staged[1]
    assert json.loads(cache._approval_path(packet).read_text(encoding="utf-8"))["approved_by"] in (
        "A",
        "B",
    )


def test_the_approve_box_has_all_of_a_documents_text(tmp_path):
    """Its header, list numbers, nested tables and wrapped rows, and what can't be shown."""
    packet = tmp_path / "packet"
    packet.mkdir()
    cell = "<w:tr><w:tc>{}</w:tc></w:tr>".format
    inner = f"<w:tbl>{cell(para('Inner'))}</w:tbl>"
    nested = f"<w:tbl>{cell(para('Outer') + inner)}</w:tbl>"
    wrapped = f"<w:tbl><w:sdt><w:sdtContent>{cell(para('Wrapped'))}</w:sdtContent></w:sdt></w:tbl>"
    make_package(
        packet,
        item("Built") + nested + wrapped + "<w:p><w:r><w:object/></w:r></w:p>"
        '<w:sectPr><w:headerReference r:id="r1"/></w:sectPr>',
        **{"numbering.xml": margin_xml("numbering", numbering(fmt="decimal", text="%1."))},
        **{"header1.xml": margin_xml("hdr", para("Jane Doe"))},
        **{"_rels/document.xml.rels": rels(r1="header1.xml")},
    )
    [doc] = previews.Previews(tmp_path / "previews").preview(packet, include_layout=False)[
        "documents"
    ]
    *lines, note = doc["text"].split("\n")
    assert lines == ["Jane Doe", "1. Built", "Outer Inner", "Wrapped"]
    assert note.startswith("Note: ") and "isn't shown" in note
