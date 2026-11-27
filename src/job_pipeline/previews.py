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
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from job_pipeline import pages

KEEP_DAYS = 30  # a preview not rendered or shown for this long is dropped at the next render
_RENDERING = threading.Lock()  # one render at a time, across every account's Previews


class Previews:
    """One account's cache of rendered PDFs, in a folder of its own outside its packets."""

    def __init__(self, folder: Path, exporters: Mapping[str, pages.Exporter] | None = None):
        self.folder = Path(folder)
        self.exporters = exporters  # None: pages.EXPORTERS, read at each render

    def available(self) -> bool:
        """Whether this server has an exporter to render with."""
        return pages.available(self.exporters)

    def pdf(self, docx: Path) -> Path:
        """The PDF of docx as it is now, rendered the first time this version is asked for.
        pages.Unavailable when no exporter is installed, pages.ExportError when every one
        fails; neither leaves anything cached."""
        data = Path(docx).read_bytes()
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
