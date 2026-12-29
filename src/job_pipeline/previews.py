"""The review's PDF of each packet .docx: rendered by pages, outside the agent and the packet
folder, and cached per file version so reopening a review doesn't render it again.

A version is the file's content: the cache keeps each PDF under the SHA-256 of the .docx it
came from, so a revision that rewrites a document renders it anew and an unchanged one never
does. The bytes hashed are the bytes rendered (a snapshot copy), so a file rewritten while it
renders can't be cached under the wrong version. Renders run one at a time on the server:
Word's automation copes badly with two at once, and two reviews of one document then share
the first one's PDF.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from job_pipeline import docx_page, pages, redact, references

KEEP_DAYS = 30  # a preview not rendered or shown for this long is dropped at the next render
UNREADABLE = "(This file can't be shown here: download it to read it.)"
_RENDERING = threading.Lock()  # one render at a time, across every account's Previews
_PUBLISHING = threading.Lock()  # Windows can reject simultaneous replacement of one target
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_VERSION = re.compile(r"[0-9a-f]{64}")  # a file's SHA-256, as Previews.version gives it
_ANSWER_HEADING = re.compile(r"^##\s+(\d+)\.\s*(.+)$")
_FENCE_LINE = re.compile(r"^(`{3,})([^`]*)$")  # the fence and its info string ("text")
_NEWLINE = re.compile(r"\r\n|\r|\n")
# "CV" as a word of a file name (Jane_Doe_CV, JaneDoeCV), not letters of a name (McVey)
_CV = re.compile(r"(?<![A-Za-z])[Cc][Vv](?![A-Za-z])|(?<=[a-z])CV(?![A-Za-z])")


class ApprovalRequired(Exception):
    """Raised when building or exporting a packet archive before the packet is approved."""


class PacketChanged(RuntimeError):
    """Raised when approving a packet whose files aren't the ones the person was shown."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _plain_text(value: object, *, multiline: bool = False) -> str:
    """Convert value to plain text without control chars. Paths in it stay: use it only for what
    the person approves as written, and _safe_text for anything else."""
    if value is None:
        return ""
    text = str(value)
    text = _CONTROL_CHARS.sub("", text)
    if not multiline:
        text = " ".join(text.splitlines()).strip()
    return text


def _safe_text(value: object, *, multiline: bool = False) -> str:
    """Convert value to plain text safe for UI rendering (no control chars or server paths)."""
    return redact.paths(_plain_text(value, multiline=multiline))


def _safe_url(value: object) -> str:
    """Allow only http/https web URLs; return '' for anything else (e.g. javascript:, file:)."""
    raw = _safe_text(value).strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:  # malformed authority, such as an unmatched IPv6 bracket
        return ""
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return raw
    return ""


def sanitize_job_metadata(job: Mapping | None) -> dict:
    """Return job metadata sanitized for plain-text rendering."""
    if not job:
        return {}
    out: dict = {}
    for key, val in job.items():
        k = _safe_text(key)
        if not k:
            continue
        if k == "url":
            out[k] = _safe_url(val)
        elif isinstance(val, bool) or val is None:
            out[k] = val
        elif isinstance(val, (int, float)):
            out[k] = val
        elif isinstance(val, str):
            out[k] = _safe_text(val, multiline=(k in ("notes", "description", "summary")))
        else:
            out[k] = _safe_text(val)
    return out


def _packet_key(packet: Path | str) -> str:
    """Stable SHA-256 key for a packet folder, regardless of path input type."""
    ident = os.path.normcase(str(Path(packet).resolve()))
    return hashlib.sha256(ident.encode("utf-8")).hexdigest()


def _packet_name(packet: Path | str) -> str:
    return _safe_text(Path(packet).name or str(packet))


def _packet_files(packet: Path) -> tuple[list[Path], Path | None, Path | None]:
    """Return sorted (.docx files, answers.md and references.md, None for one it lacks)
    directly inside packet."""
    if not packet.is_dir():
        return [], None, None
    docx_files: list[Path] = []
    answers: Path | None = None
    picked: Path | None = None
    for entry in sorted(packet.iterdir(), key=lambda p: p.name):
        if not entry.is_file() or entry.is_symlink():
            continue
        if entry.name.startswith(".") or entry.name.startswith("~$"):
            continue
        if entry.suffix.lower() == ".docx":
            docx_files.append(entry)
        elif entry.name == "answers.md":
            answers = entry
        elif entry.name == references.FILE:
            picked = entry
    return docx_files, answers, picked


def _content_digest(files: Mapping[str, bytes]) -> str:
    """Digest the exact named bytes that will be exported."""
    h = hashlib.sha256()
    for name, data in sorted(files.items()):
        encoded_name = name.encode("utf-8")
        h.update(len(encoded_name).to_bytes(8, "big"))
        h.update(encoded_name)
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)
    return h.hexdigest()


def _packet_snapshot(packet: Path | str) -> dict[str, bytes] | None:
    """Read the generated packet files once; None means no packet is present."""
    path = Path(packet)
    if not path.is_dir():
        return None
    try:
        docx_files, *texts = _packet_files(path)
        files = [*docx_files, *(text for text in texts if text is not None)]
        return {file.name: file.read_bytes() for file in files}
    except OSError:
        return None  # removed or replaced while taking the snapshot


def _packet_digest(packet: Path | str) -> str | None:
    """Content digest of a packet's generated .docx documents, answers.md and
    references.md."""
    snapshot = _packet_snapshot(packet)
    return _content_digest(snapshot) if snapshot is not None else None


def answer_sections(lines: Iterable[str]) -> list[dict]:
    """The questions of answers.md's lines, exactly as written: each one's number, question,
    help_text, answer and length, any other lines it has outside its fence (other), the lines
    it covers (start, end) and the fence left open at its end (unclosed, "" for none). Where
    its parts are: the lines its fenced draft covers (fenced, None without one), its Length
    line's (length_at, None without one) and the other lines' (other_at).

    A fence closes only on one at least as long, so a draft may hold shorter ones. Each
    question has one fenced draft: a fence line after it is what an older file's draft was cut
    short by, and opens nothing, so it can't hide the questions below."""
    sections: list[dict] = []
    current: dict | None = None
    fence = ""  # the open fence
    draft: list[str] | None = None  # the current question's fenced lines, once it has any
    total = 0
    for i, line in enumerate(lines):
        total = i + 1
        stripped = line.strip()
        mark = _FENCE_LINE.match(stripped)
        if fence:
            if mark and len(mark.group(1)) >= len(fence) and not mark.group(2):
                fence = ""
                if current is not None:
                    current["fenced"] = (current["fenced"][0], i + 1)
            else:
                draft.append(line)
        elif mark and draft is None:
            fence, draft = mark.group(1), []
            if current is not None:
                current["draft"] = draft
                current["fenced"] = (i, i + 1)
        elif m := _ANSWER_HEADING.match(stripped):
            if current is not None:
                current["end"] = i
            draft = None
            current = {
                "number": int(m.group(1)),
                "question": m.group(2),
                "help_text": "",
                "length": "",
                "length_at": None,
                "other": [],
                "other_at": [],
                "fenced": None,
                "start": i,
                "draft": [],
            }
            sections.append(current)
        elif current is not None:
            if stripped.startswith("Help text:"):
                current["help_text"] = stripped.removeprefix("Help text:").strip()
            elif stripped.startswith("Length:"):
                current["length"] = stripped.removeprefix("Length:").strip()
                current["length_at"] = i
            elif stripped:
                current["other"].append(stripped)
                current["other_at"].append(i)
                if mark and current["length_at"] is None:  # the rest of a draft cut short
                    current["fenced"] = (current["fenced"][0], i + 1)
    if current is not None:
        current["end"] = total
        if fence:
            current["fenced"] = (current["fenced"][0], total)
    for section in sections:
        section["answer"] = "\n".join(section.pop("draft")).strip()
        section["unclosed"] = fence if section is current else ""
    return sections


def parse_answers(text: str) -> list[dict]:
    """Parse answers.md into structured plain-text items to show, with their paths as
    written. Never write them back: control characters are gone (see answer_sections for the
    exact text)."""
    return [
        {
            "number": section["number"],
            "question": _plain_text(section["question"]),
            "help_text": _plain_text(section["help_text"]),
            "answer": _plain_text(section["answer"], multiline=True).strip(),
            "length": _plain_text(section["length"]),
        }
        for section in answer_sections(_NEWLINE.split(text))
    ]


class Previews:
    """One account's cache of rendered PDFs and per-packet approval metadata, outside packets."""

    def __init__(
        self,
        folder: Path,
        exporters: Mapping[str, pages.Exporter] | None = None,
        *,
        approvals_dir: Path | None = None,
    ):
        self.folder = Path(folder)
        self.exporters = exporters  # None: pages.EXPORTERS, read at each render
        self.approvals_dir = (
            Path(approvals_dir) if approvals_dir is not None else self.folder / "approvals"
        )

    def available(self) -> bool:
        """Whether this server has an exporter to render with."""
        return pages.available(self.exporters)

    @staticmethod
    def version(docx: Path) -> str:
        """The version of docx as it is now, the name pdf keeps its PDF under: it says nothing
        of where the file is. "" when it can't be read."""
        try:
            return hashlib.sha256(Path(docx).read_bytes()).hexdigest()
        except OSError:
            return ""

    def cached(self, version: str) -> Path | None:
        """The PDF kept for that version of a document; None when there is none (or version,
        which a browser sends, isn't one)."""
        if not _VERSION.fullmatch(version):
            return None
        cached = self.folder / f"{version}.pdf"
        return cached if self._fresh(cached) else None

    def pdf(self, docx: Path) -> Path:
        """The PDF of docx as it is now, rendered the first time this version is asked for.
        pages.Unavailable when no exporter is installed, pages.ExportError when every one
        fails; neither leaves anything cached."""
        return self.pdf_of(Path(docx).read_bytes())

    def pdf_of(self, data: bytes) -> Path:
        """As pdf, for a .docx's bytes already read, whatever its file holds since."""
        cached = self.folder / f"{hashlib.sha256(data).hexdigest()}.pdf"
        if self._fresh(cached):
            return cached
        with _RENDERING:
            if self._fresh(cached):  # rendered by the request this one waited on
                return cached
            self.folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix="job-pipeline-preview-", ignore_cleanup_errors=True
            ) as tmp:
                snapshot = Path(tmp) / pages.COPY
                snapshot.write_bytes(data)
                # rendered into the cache folder under a dot name, then moved into place, so
                # a reader never sees half a PDF
                part = self.folder / f".{cached.name}.part"
                try:
                    pages.render(snapshot, part, self.exporters)
                    self._prune()
                    part.replace(cached)
                finally:
                    part.unlink(missing_ok=True)
        return cached

    @staticmethod
    def _fresh(cached: Path) -> bool:
        """Whether cached is there, marking it used now so pruning keeps it."""
        if not cached.is_file():
            return False
        try:
            cached.touch()
        except OSError:
            pass  # still there to send: only its pruning date stays old
        return True

    def _prune(self) -> None:
        """Drop previews not used for KEEP_DAYS."""
        cutoff = time.time() - KEEP_DAYS * 86400
        for old in self.folder.glob("*.pdf"):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass  # gone already, or open for sending on Windows: next time

    # --- per-packet approval persistence, archive gating, and structured previews ---

    def _approval_path(self, packet: Path | str) -> Path:
        return self.approvals_dir / f"{_packet_key(packet)}.json"

    def _write_approval(self, path: Path, payload: Mapping) -> None:
        self.approvals_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
        os.close(fd)
        part = Path(name)
        try:
            part.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            with _PUBLISHING:
                part.replace(path)
        finally:
            part.unlink(missing_ok=True)

    @staticmethod
    def _empty_approval(packet: Path | str) -> dict:
        return {
            "approved": False,
            "packet": _packet_name(packet),
            "approved_at": None,
            "approved_by": "",
            "note": "",
            "digest": None,
            "cleared_at": None,
            "cleared_reason": "",
        }

    def approval(self, packet: Path | str) -> dict:
        """Read persisted approval metadata for packet; clears stale approval if revised."""
        path = self._approval_path(packet)
        if not path.is_file():
            return self._empty_approval(packet)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty_approval(packet)
        if not isinstance(data, dict):
            return self._empty_approval(packet)
        out = self._empty_approval(packet) | {
            k: data[k] for k in self._empty_approval(packet) if k in data
        }
        out["approved"] = bool(out.get("approved"))
        if out["approved"]:
            current = _packet_digest(packet)
            if current is None or out.get("digest") != current:
                return self.clear_approval(packet, reason="revised")
        return out

    def is_approved(self, packet: Path | str) -> bool:
        """Whether packet currently has valid persisted approval."""
        return bool(self.approval(packet).get("approved"))

    def approve(
        self,
        packet: Path | str,
        *,
        approved_by: str = "",
        note: str = "",
        shown: str | None = None,
    ) -> dict:
        """Persist explicit approval metadata for packet under approvals_dir. PacketChanged,
        recording nothing, when shown (the digest preview gave) isn't the packet's digest now."""
        digest = _packet_digest(packet)
        if digest is None:
            raise FileNotFoundError(f"Packet {_packet_name(packet)} does not exist")
        if shown is not None and shown != digest:
            raise PacketChanged(f"Packet {_packet_name(packet)} changed since it was shown")
        payload = {
            "approved": True,
            "packet": _packet_name(packet),
            "approved_at": _now_iso(),
            "approved_by": _safe_text(approved_by),
            "note": _safe_text(note),
            "digest": digest,
            "cleared_at": None,
            "cleared_reason": "",
        }
        self._write_approval(self._approval_path(packet), payload)
        return payload

    def clear_approval(self, packet: Path | str, *, reason: str = "revised") -> dict:
        """Clear persisted approval metadata for packet (e.g. after document/answer revision)."""
        payload = {
            "approved": False,
            "packet": _packet_name(packet),
            "approved_at": None,
            "approved_by": "",
            "note": "",
            "digest": None,
            "cleared_at": _now_iso(),
            "cleared_reason": _safe_text(reason),
        }
        self._write_approval(self._approval_path(packet), payload)
        return payload

    mark_revised = clear_approval

    def approved_files(self, packet: Path | str) -> dict[str, bytes]:
        """The .docx files, answers.md and references.md of packet by name, exactly the bytes
        its approval covers, so an archive of them holds nothing changed since.
        ApprovalRequired when it isn't approved as it is now."""
        packet_path = Path(packet)
        approved = self.approval(packet_path)
        if not approved["approved"]:
            raise ApprovalRequired(
                f"Packet {_packet_name(packet_path)} must be approved before exporting an archive"
            )
        snapshot = _packet_snapshot(packet_path)
        if not snapshot or _content_digest(snapshot) != approved["digest"]:
            self.clear_approval(packet_path, reason="revised")
            raise ApprovalRequired(f"Packet {_packet_name(packet_path)} changed since approval")
        return snapshot

    def build_archive(
        self,
        packet: Path | str,
        out: Path | None = None,
        *,
        include_pdfs: bool | None = None,
    ) -> Path:
        """Build a zip archive of packet's DOCX files, answers, and PDFs; blocked until approved."""
        packet_path = Path(packet)
        snapshot = self.approved_files(packet_path)
        want_pdfs = self.available() if include_pdfs is None else bool(include_pdfs)
        if want_pdfs and not self.available():
            raise pages.Unavailable("No PDF exporter is available")

        dest = (
            Path(out) if out is not None else self.folder / "archives" / f"{packet_path.name}.zip"
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".part", dir=dest.parent)
        os.close(fd)
        part = Path(name)
        try:
            with tempfile.TemporaryDirectory(prefix="job-pipeline-export-") as tmp:
                rendered_pdfs: list[tuple[str, Path]] = []
                if want_pdfs:
                    for name, data in snapshot.items():
                        if not name.lower().endswith(".docx"):
                            continue
                        doc = Path(tmp) / name
                        doc.write_bytes(data)
                        rendered_pdfs.append((f"{doc.stem}.pdf", self.pdf(doc)))
                with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as zf:
                    for name, data in snapshot.items():
                        zf.writestr(name, data)
                    for pdf_name, pdf_path in rendered_pdfs:
                        zf.write(pdf_path, pdf_name)
            if _packet_digest(packet_path) != _content_digest(snapshot) or not self.is_approved(
                packet_path
            ):
                self.clear_approval(packet_path, reason="revised")
                raise ApprovalRequired(f"Packet {_packet_name(packet_path)} changed during export")
            with _PUBLISHING:
                part.replace(dest)
        finally:
            part.unlink(missing_ok=True)
        return dest

    export_archive = build_archive

    def preview(
        self,
        packet: Path | str,
        *,
        job: Mapping | None = None,
        include_pdf: bool = False,
        include_layout: bool = True,
    ) -> dict:
        """Return structured previews of packet's documents and answers with safe job metadata.

        Each file is read once, and digest is that of the bytes read: what approve takes as
        shown, so an approval covers only what this preview says ("" when a file couldn't be
        read, which matches no packet)."""
        packet_path = Path(packet)
        read: dict[str, bytes | None] = {}  # every file an archive would hold, as shown
        docx_files, answers, picked = _packet_files(packet_path)
        can_pdf = bool(include_pdf and self.available())

        documents: list[dict] = []
        for doc in docx_files:
            lower = doc.name.lower()
            if lower.endswith("_references.docx"):
                kind = "references"
            elif "resume" in lower or _CV.search(doc.stem):
                kind = "resume"
            elif "letter" in lower or "cover" in lower:
                kind = "letter"
            else:
                kind = "document"
            layout: dict | None = None
            text = ""
            pdf_path: str | None = None
            read[doc.name] = None
            try:
                read[doc.name] = data = doc.read_bytes()
                with tempfile.TemporaryDirectory(
                    prefix="job-pipeline-shown-", ignore_cleanup_errors=True
                ) as tmp:
                    copy = Path(tmp) / doc.name
                    copy.write_bytes(data)
                    if can_pdf:
                        try:
                            pdf_path = str(self.pdf(copy))
                        except (pages.Unavailable, pages.ExportError, OSError):
                            pdf_path = None
                    layout = docx_page.read(copy)
                    text = _plain_text(docx_page.text(layout), multiline=True)
            except ValueError:
                text = UNREADABLE  # not a readable .docx
            except OSError:
                text, read[doc.name] = UNREADABLE, None
            documents.append(
                {
                    "name": doc.name,
                    "kind": kind,
                    "text": text,
                    "layout": layout if include_layout else None,
                    "pdf": pdf_path,
                }
            )

        if answers is not None:
            read[answers.name] = data = answers.read_bytes()
            with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace") as lines:
                raw_answers = _plain_text(lines.read(), multiline=True)
            answers_preview = {
                "present": True,
                "file": answers.name,
                "text": raw_answers,
                "items": parse_answers(raw_answers),
            }
        else:
            answers_preview = {"present": False, "file": "answers.md", "text": "", "items": []}

        references_preview = {"present": False, "file": references.FILE, "text": ""}
        if picked is not None:
            read[picked.name] = data = picked.read_bytes()
            text = _plain_text(data.decode("utf-8", errors="replace"), multiline=True)
            references_preview |= {"present": True, "text": text}

        digest = "" if None in read.values() else _content_digest(read)
        # Approval must describe the files now being shown, after any slow PDF rendering.
        approval_state = self.approval(packet_path)
        if approval_state["approved"] and approval_state["digest"] != digest:
            approval_state = approval_state | {"approved": False}

        return {
            "packet": _packet_name(packet_path),
            "digest": digest,
            "approved": approval_state["approved"],
            "approval": approval_state,
            "job": sanitize_job_metadata(job),
            "documents": documents,
            "answers": answers_preview,
            "references": references_preview,
        }
