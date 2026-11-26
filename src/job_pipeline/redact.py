"""Keep the server's folders out of error text the page is shown.

An error message can name a file by its full path, which tells whoever reads the page how the
server's folders are laid out. paths() keeps only each path's last part (its file or folder
name), so a message the person can act on still reads the same: "Can't read prefs.yaml: ...".
The full error goes to the server log instead.
"""

from __future__ import annotations

import re

_SEP = r"[\\/]+"  # an OSError's text quotes its file, so each backslash may come doubled
# A folder's name may hold spaces on Windows ("C:\Users\Ada Lovelace\..."), since it ends at a
# separator; the last part may not, or the rest of the sentence would go with it.
_WIN_DIR = r"[^\\/:*?\"'<>|\r\n;,]+"
_POSIX_DIR = r"[^\\/:*?\"'<>|\s;,]+"
_LAST = r"[^\\/:*?\"'<>|\s;,]*"
_PATH = re.compile(
    # C:\..., C:/... or \\server\share\...
    rf"(?<![\w.])(?:[A-Za-z]:{_SEP}|\\{{2,4}}(?=\w))(?:{_WIN_DIR}{_SEP})*{_LAST}"
    # /srv/app/...: at least one folder, so /api alone or a URL's path is left alone
    rf"|(?<![\w.:/\\~-])/(?:{_POSIX_DIR}/+)+{_LAST}"
)


def _last(match: re.Match) -> str:
    parts = [p for p in re.split(_SEP, match.group()) if p]
    return parts[-1] if parts else ""


def paths(text: str) -> str:
    """text with each absolute path in it cut to its last part."""
    return _PATH.sub(_last, text)
