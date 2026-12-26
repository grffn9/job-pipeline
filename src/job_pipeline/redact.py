"""Keep the server's folders, and anyone's AI keys, out of error text.

An error message can name a file by its full path, which tells whoever reads the page how the
server's folders are laid out. paths() keeps only each path's last part (its file or folder
name), so a message the person can act on still reads the same: "Can't read prefs.yaml: ...".
The full error goes to the server log instead.

keys() puts [key] where a text names an AI key or token: providers quote them, as Google does
for a suspended key. It belongs where the text arrives, before anything shortens it (half a key
no longer matches), so the page, the log and the ledgers are all given the clean text. A key
nobody handed it, such as one replaced since the text was saved or a plan's sign-in token, is
known by its shape. clean_files() does the same to files already written.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import stat
import tempfile
import time
from collections.abc import Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

from . import service_tokens

# The variables that hold an AI key or sign-in token, for this process or a CLI it starts, and
# this app's own secrets.
KEY_VARS = (
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY", "GROQ_API_KEY", "XAI_API_KEY", "MISTRAL_API_KEY",
    "AI_PLANS_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
    *service_tokens.APP_SECRET_VARS,
)  # fmt: skip
# Anything shorter is a stand-in for a local server that needs no key, such as "ollama" or
# "lm-studio": a word that useful messages and answers hold. Every key accounts.py accepts is
# longer.
SHORTEST_KEY = 16
# Where a key may begin: not inside a word ("task-or-..."), unless what comes before it only
# looks like one: the end of an escape in a URL, JSON or Python's quoting, or of a terminal's
# colour code.
_START = (
    r"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2})|(?<=\\[nrtbf])|(?<=\\u[0-9A-Fa-f]{4})"
    r"|(?<=\\x[0-9A-Fa-f]{2})|(?<=[0-9;\[][mK]))"
)
# A run of 16 letters and digits with a digit in it, which a key's random part has and the words of
# a link don't.
_RANDOM = (
    r"(?=[A-Za-z0-9_-]{0,99}(?<![A-Za-z0-9])(?=[A-Za-z0-9]{16})[A-Za-z]{0,99}[0-9])"
    r"[A-Za-z0-9_-]{20,}"
)
# The keys accounts.py accepts, the owner's ai-plans token (plans.<id>.<signature>) and Claude
# Code's sign-in tokens (sk-ant-oat, sk-ant-ort). Links hold "sk-" too, for Slovakia or
# Saskatchewan, and a kind of key may be a word in one
# ("sk-admin-assistant-...", "sk-proj-manager-..."). OpenAI's keys hold "OpenAI" in base64,
# T3BlbkFJ, after the first half of their random part, which also tells one named after a person
# or service ("sk-None-...", "sk-my-service-...") from a link; any other sk- key is one long run
# of letters and digits. What comes before a digit or that mark is only looked through so far, or
# a long run of "sk-sk-..." would take minutes. DeepSeek's keys are sk- and 32 hex digits, Groq's
# gsk_ and xAI's xai- before a long run with a digit in it. Mistral's have no prefix: 32 letters
# and digits standing alone, with an upper and lower case letter and a digit in them, which a hex
# hash, a word or a run cut out of a longer one doesn't have (a made-up name of just that shape is
# taken for one).
_SHAPES = re.compile(
    r"sk-ant-[A-Za-z0-9_-]{20,}"
    r"|AIza[A-Za-z0-9_-]{30,}"
    rf"|{_START}(?:"
    rf"sk-(?:or|proj|svcacct|admin)-{_RANDOM}"
    r"|sk-[A-Za-z0-9_-]{1,150}T3BlbkFJ[A-Za-z0-9_-]*"
    r"|sk-[A-Za-z0-9]{40,}"
    r"|sk-(?=[a-f]{0,31}[0-9])[0-9a-f]{32}(?![A-Za-z0-9_-])"
    r"|(?:gsk_|xai-)(?=[A-Za-z]{0,99}[0-9])[A-Za-z0-9]{40,}"
    r"|gh[opusr]_[A-Za-z0-9]{36}(?![A-Za-z0-9_])"
    r"|(?:gh[opusr]_|github_pat_)(?=[A-Za-z_]{0,99}[0-9])[A-Za-z0-9_]{20,}"
    r"|(?<![_-])(?=[a-z0-9]{0,31}[A-Z])(?=[A-Z0-9]{0,31}[a-z])(?=[A-Za-z]{0,31}[0-9])"
    r"[A-Za-z0-9]{32}(?![A-Za-z0-9_-])"
    r"|plans\.[A-Za-z0-9_-]{10,700}\.[0-9a-f]{64}"
    r")"
)

# The most clean_files does, so nothing an agent leaves behind can hold the server up: bytes of
# one file it reads, and seconds it goes on starting new ones. START_SECONDS is for everything the
# server cleans before its page is up, in all accounts together.
BIGGEST_FILE = 20_000_000
CLEAN_SECONDS = 10.0
START_SECONDS = 30.0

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


def _open_plain(path: Path, flags: int) -> BinaryIO | None:
    """path opened, or None for anything but an ordinary file. An agent may have put something
    else where its log was: a link leads to a file that isn't ours to change, and a pipe would
    keep us waiting for good. The file is looked at again once open, as it may be swapped for
    one of those in between."""
    if not stat.S_ISREG(path.lstat().st_mode):
        return None
    for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC", "O_BINARY"):  # each where it exists
        flags |= getattr(os, flag, 0)
    fd = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    return os.fdopen(fd, "rb" if flags & os.O_WRONLY == 0 else "wb")


def _read_plain(path: Path, most: int | None) -> str | None:
    """A text file's text; None if it isn't an ordinary file or holds more than most bytes."""
    file = _open_plain(path, os.O_RDONLY)
    if file is None:
        return None
    with file:
        data = file.read() if most is None else file.read(most + 1)
    if most is not None and len(data) > most:
        return None
    return data.decode("utf-8", errors="replace")


def _write_over(path: Path, text: str) -> None:
    """Put text in path, which something the agent left running may hold open. The file is only
    cut to its new length once the text is in it, so a write that fails never empties it."""
    file = _open_plain(path, os.O_WRONLY)
    if file is None:
        raise OSError(f"{path.name} is no longer an ordinary file")
    with file:
        file.write(text.encode("utf-8"))
        file.truncate()


def _replace(path: Path, text: str, read: os.stat_result) -> None:
    """Put text in path whole or not at all, as a full disk would otherwise cut it short. read is
    how the file was before it was read: a run still going may have added to it since, which
    would be lost, so that is an OSError."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(text.encode("utf-8"))
        # mkstemp makes it owner-only; one nobody may write couldn't be removed on Windows
        os.chmod(tmp, stat.S_IMODE(read.st_mode) | stat.S_IWUSR)
        now = path.lstat()
        if (now.st_mtime_ns, now.st_size) != (read.st_mtime_ns, read.st_size):
            raise OSError(f"{path.name} was written to while it was cleaned")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def clean_file(path: Path, secrets: Iterable[str | None], most: int | None = None) -> str | None:
    """A text file's text without the keys, which then leave the file too; None, and the file
    left alone, if it isn't an ordinary file or holds more than most bytes. OSError if it can't
    be read. One that can't be written keeps its keys."""
    text = _read_plain(path, most)
    if text is None:
        return None
    clean = keys(text, secrets)
    if clean != text:
        with suppress(OSError):
            _write_over(path, clean)
    return io.StringIO(clean, newline=None).read()  # with the line ends read_text gives


def clean_files(
    root: Path,
    patterns: Iterable[str],
    secrets: Iterable[str | None],
    until: float | None = None,
    whole: bool = False,
) -> None:
    """Take keys out of the files under root that match the glob patterns. It never fails for
    what a file is or holds: one that can't be cleaned, or that is reached through a link, is
    skipped and counted in the log. It starts no file after until on time.monotonic's clock, by
    default CLEAN_SECONDS from now. whole puts a new file in place of each it changes, for
    records of which half would be no use; an agent's log may still be open elsewhere, so that
    is written over."""
    root, secrets = Path(root), list(secrets)
    until = time.monotonic() + CLEAN_SECONDS if until is None else until
    skipped = 0
    for path in (p for pattern in patterns for p in root.glob(pattern)):
        if time.monotonic() > until:
            logging.getLogger(__name__).warning(
                "stopped cleaning %s, out of time: some files in it may still name an AI key", root
            )
            break
        try:
            ours = path.resolve() == root.resolve() / path.relative_to(root)
            read = path.lstat()
            text = _read_plain(path, BIGGEST_FILE) if ours else None
            if text is None:
                skipped += 1
            elif (clean := keys(text, secrets)) != text:
                if whole:
                    _replace(path, clean, read)
                else:
                    _write_over(path, clean)
        except Exception:  # noqa: BLE001 - whatever it is, the server goes on
            skipped += 1
    if skipped:
        logging.getLogger(__name__).warning(
            "didn't clean %d file(s) in %s, which may still name an AI key: links, pipes, too big, "
            "damaged, or not ours to read or write", skipped, root,
        )  # fmt: skip


def paths(text: str) -> str:
    """text with each absolute path in it cut to its last part."""
    return _PATH.sub(_last, text)
