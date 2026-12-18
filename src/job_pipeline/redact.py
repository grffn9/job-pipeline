"""Keep the server's folders, and anyone's AI keys, out of error text.

An error message can name a file by its full path, which tells whoever reads the page how the
server's folders are laid out. paths() keeps only each path's last part (its file or folder
name), so a message the person can act on still reads the same: "Can't read prefs.yaml: ...".
The full error goes to the server log instead.

keys() puts [key] where a text names an AI key or token: providers quote them, as Google does
for a suspended key. It belongs where the text arrives, before anything shortens it (half a key
no longer matches), so the page, the log and the ledgers are all given the clean text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from urllib.parse import quote

# The variables that hold an AI key or sign-in token, for this process or a CLI it starts.
KEY_VARS = (
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
    "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
)  # fmt: skip
# Anything shorter is a stand-in for a local server that needs no key, such as "ollama": a word
# that useful messages hold.
SHORTEST_KEY = 8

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


def env_keys(environ: Mapping[str, str]) -> list[str]:
    """The AI keys and tokens an environment holds."""
    return [value for name, value in environ.items() if name.upper() in KEY_VARS]


def keys(text: str, secrets: Iterable[str | None]) -> str:
    """text with [key] in place of each secret, also where one is written as in a URL or JSON."""
    forms = set()
    for secret in secrets:
        key = (secret or "").strip()
        if len(key) >= SHORTEST_KEY:
            forms |= {key, quote(key, safe="", errors="replace"), json.dumps(key)[1:-1]}
    for form in sorted(forms, key=len, reverse=True):  # one that holds another goes whole
        text = text.replace(form, "[key]")
    return text


def paths(text: str) -> str:
    """text with each absolute path in it cut to its last part."""
    return _PATH.sub(_last, text)
