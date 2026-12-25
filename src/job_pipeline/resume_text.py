"""The text of a resume file, read without any tool, for an AI prompt.

`from_bytes` reads one uploaded file, `labelled` a saved one under the name it is shown by, and
`uploaded` finds the setup survey's uploaded resume. Packets (`packet_api`) and interview prep
(`interview_prep`) both read resumes here. The text is untrusted: callers send it as data, only to
the account's own AI, and nothing here logs it.
"""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path, PurePosixPath

from . import apply, onboarding

MAX_PDF_PAGES = 30
MAX_DOCX_XML = 20 * 1024 * 1024
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class Unreadable(ValueError):
    """A file that isn't what its type says or has no text; names only the file's shown name."""


def shown_name(name: object) -> str:
    """An uploaded file's name as shown back: its last part only, without control characters."""
    last = PurePosixPath(str(name or "").replace("\\", "/")).name
    return CONTROL_CHARS.sub("", last).strip()[:120]


def from_bytes(ext: str, data: bytes, shown: str) -> str:
    """The text of a .txt, .docx or .pdf file's bytes, or Unreadable."""
    try:
        if ext == ".txt":
            if b"\x00" in data:
                raise ValueError("binary")
            text = data.decode("utf-8-sig")
        elif ext == ".docx":
            if not data.startswith(b"PK\x03\x04"):
                raise ValueError("not a zip")
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if z.getinfo("word/document.xml").file_size > MAX_DOCX_XML:
                    raise ValueError("too large")
            text = apply.docx_text(io.BytesIO(data))  # type: ignore[arg-type]
        else:
            if not data.startswith(b"%PDF"):
                raise ValueError("not a PDF")
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                raise ValueError("encrypted")
            if len(reader.pages) > MAX_PDF_PAGES:
                raise ValueError("too many pages")
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception:
        raise Unreadable(f"'{shown}' isn't a readable {ext} file") from None
    text = CONTROL_CHARS.sub("", text).strip()
    if not text:
        raise Unreadable(f"'{shown}' has no text we can read")
    return text


def labelled(name: str, path: Path) -> str:
    """A saved file's text under its name; "" when it can't be read or has none."""
    ext = path.suffix.lower()
    try:
        if ext in (".md", ".txt"):
            text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
        elif ext in (".docx", ".pdf"):
            text = from_bytes(ext, path.read_bytes(), name)
        else:  # .doc, .odt and .rtf: no reader for them here
            return ""
    except (OSError, Unreadable):
        return ""
    return f"{name}:\n{text}" if text else ""


def uploaded(survey: Path) -> str:
    """The labelled text of the resume uploaded in one account's survey folder; "" when there is
    none, or none readable. Never through a link: Onboarding.uploaded refuses one."""
    try:
        found = onboarding.Onboarding(survey).uploaded("resume")
    except (onboarding.OnboardingError, OSError):
        return ""
    return labelled(shown_name(found[1]), found[0]) if found else ""
