"""Keep the server's folders, and anyone's AI keys, out of error text.

An error message can name a file by its full path, which tells whoever reads the page how the
server's folders are laid out. paths() keeps only each path's last part (its file or folder
name), so a message the person can act on still reads the same: "Can't read prefs.yaml: ...".
The full error goes to the server log instead.

keys() puts [key] where a text names an AI key or token: providers quote them, as Google does
for a suspended key. It belongs where the text arrives, before anything shortens it (half a key
no longer matches), so the page, the log and the ledgers are all given the clean text. A key
nobody handed it, such as one replaced since the text was saved or a plan's sign-in token, is
known by its shape.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from urllib.parse import quote

from . import service_tokens

# The variables that hold an AI key or sign-in token, for this process or a CLI it starts, and
# this app's own secrets.
KEY_VARS = (
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
    "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
    *service_tokens.APP_SECRET_VARS,
)  # fmt: skip
# Anything shorter is a stand-in for a local server that needs no key, such as "ollama" or
# "lm-studio": a word that useful messages and answers hold. Every key accounts.py accepts is
# longer.
SHORTEST_KEY = 16
# Where a key may begin: not inside a word ("task-or-..."), unless a URL escape comes before it.
_START = r"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f][0-9A-Fa-f]))"
# The keys accounts.py accepts and Claude Code's sign-in tokens (sk-ant-oat, sk-ant-ort). The
# shapes that ordinary text could take, such as a link's "sk-bratislava-...", need a digit too
# (looked for only so far, or a long run of "sk-sk-..." would take minutes).
_SHAPES = re.compile(
    r"sk-ant-[A-Za-z0-9_-]{20,}"
    r"|AIza[A-Za-z0-9_-]{30,}"
    rf"|{_START}(?:"
    r"sk-or-(?=[A-Za-z_-]{0,99}[0-9])[A-Za-z0-9_-]{20,}"
    r"|sk-(?=[A-Za-z_-]{0,99}[0-9])(?=[a-z0-9_-]{0,99}[A-Z])[A-Za-z0-9_-]{20,}"
    r"|(?:gh[opusr]_|github_pat_)(?=[A-Za-z_]{0,99}[0-9])[A-Za-z0-9_]{20,}"
    r")"
)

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
    """text with [key] in place of each secret, also where one is written as in a URL or JSON,
    and of anything else with the shape of an AI key."""
    forms = set()
    for secret in secrets:
        key = (secret or "").strip()
        if len(key) >= SHORTEST_KEY:
            forms |= {key, quote(key, safe="", errors="replace"), json.dumps(key)[1:-1]}
    for form in sorted(forms, key=len, reverse=True):  # one that holds another goes whole
        text = text.replace(form, "[key]")
    return _SHAPES.sub("[key]", text)


def saved(text: str) -> str:
    """An error kept in a file, which an earlier version may have saved with a key in it: without
    this server's keys and anything shaped like one."""
    return keys(text, env_keys(os.environ))


def paths(text: str) -> str:
    """text with each absolute path in it cut to its last part."""
    return _PATH.sub(_last, text)
