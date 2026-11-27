"""previews: the review's PDF of each packet .docx, rendered outside the agent and cached per
file version. No test runs LibreOffice or Word: the exporters are fakes."""

import os
import threading
import time
from pathlib import Path

import pytest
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
