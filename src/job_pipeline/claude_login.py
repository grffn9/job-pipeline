"""An account's own Claude plan (Pro or Max), signed in to Claude Code in a folder of its own.

Anthropic lets a platform host the unmodified Claude Code binary for people who sign in to it with
their own Claude plan, but no app may collect, store or relay Claude.ai credentials itself: the
sign-in must finish in Anthropic's own flow
(https://code.claude.com/docs/en/legal-and-compliance). So this module never reads or writes a
credential. It runs `claude auth login` in a pseudo-terminal with CLAUDE_CONFIG_DIR set to the
account's own folder, shows the page what Claude Code prints (its sign-in link and prompt), and
passes what the person types back to it, as any hosted terminal would. Claude Code keeps the
sign-in in that folder; the account's runs then point CLAUDE_CONFIG_DIR at it.

POSIX only: Windows has no pseudo-terminal in the standard library, so there it is unavailable.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Mapping
from pathlib import Path

try:  # POSIX
    import fcntl
    import pty
    import struct
    import termios
except ImportError:  # Windows
    pty = None

FOLDER = "claude-login"  # in the account's folder: Claude Code's own config folder for it
SIGNED_IN = ".job-pipeline-signed-in"  # written once `claude auth status` says it is
OUTPUT_LIMIT = 64_000  # characters of the terminal's output kept
LINES_SHOWN = 60
SESSION_SECONDS = 15 * 60  # a sign-in left open this long is ended
STATUS_TIMEOUT = 30
COLUMNS = 1000  # wide, so Claude Code prints its long sign-in link on one line
# Only what Claude Code needs to run: none of the server's sign-ins, keys or secrets.
ENV_ALLOW = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TZ", "LANG", "LANGUAGE",
             "SYSTEMROOT", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy",
             "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS")  # fmt: skip
ANSI = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC (titles, links)
    r"|\x1b\[[0-?]*[ -/]*[@-~]"  # CSI (colours, cursor moves, clears)
    r"|\x1b[@-Z\\-_]"  # other two-character escapes
    r"|[\x00-\x08\x0b-\x1f\x7f]"  # other control characters, but tab and newline
)


def screen_lines(raw: str) -> list[str]:
    """What a person would read from the terminal's output: escape codes dropped, and each line
    once, in the order it first appeared (a terminal UI redraws its lines many times)."""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    seen: dict[str, None] = {}
    for line in ANSI.sub("", text).split("\n"):
        line = line.rstrip()
        if line.strip():
            seen.setdefault(line, None)
    return list(seen)[-LINES_SHOWN:]


def _environ(base: Mapping[str, str], folder: Path) -> dict[str, str]:
    env = {k: v for k, v in base.items() if k in ENV_ALLOW or k.startswith("LC_")}
    return env | {"CLAUDE_CONFIG_DIR": str(folder), "TERM": "xterm-256color",
                  "COLUMNS": str(COLUMNS), "DISABLE_AUTOUPDATER": "1"}  # fmt: skip


def _open_terminal() -> tuple[int, int]:
    """A new pseudo-terminal's two ends: the one read and typed into here, and Claude Code's."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, COLUMNS, 0, 0))
    return master, slave


class ClaudeLogin:
    """One account's Claude Code sign-in: its config folder, and the sign-in terminal while it
    runs."""

    def __init__(
        self,
        account_folder: Path,
        exe: Callable[[], str | None] = lambda: shutil.which("claude"),
        environ: Mapping[str, str] | None = None,
    ):
        self.folder = Path(account_folder) / FOLDER
        self._exe = exe
        self._base = os.environ if environ is None else environ
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._fd: int | None = None
        self._output = ""
        self._state = "idle"  # idle | running | signed-in | failed
        self._error = ""
        self._timer: threading.Timer | None = None  # ends the open sign-in at SESSION_SECONDS

    # --- whether it can sign in here, and whether it has

    def unavailable(self) -> str:
        """Why this server can't sign an account in to Claude, or ""."""
        if pty is None:
            return "Signing in to Claude needs a server on macOS or Linux"
        if not self._exe():
            return "Claude Code isn't installed on this server"
        return ""

    def connected(self) -> bool:
        return (self.folder / SIGNED_IN).is_file()

    def environ(self) -> dict[str, str]:
        """What a run on this sign-in gets: Claude Code's config folder."""
        return {"CLAUDE_CONFIG_DIR": str(self.folder)}

    def _status(self) -> bool:
        """Whether Claude Code says this folder is signed in to a Claude plan."""
        exe = self._exe()
        if not exe:
            return False
        try:
            done = subprocess.run(
                [exe, "auth", "status", "--json"],
                capture_output=True,
                text=True,
                timeout=STATUS_TIMEOUT,
                env=_environ(self._base, self.folder),
                cwd=self.folder,
                check=False,
            )
            data = json.loads(done.stdout or "{}")
        except (OSError, subprocess.SubprocessError, ValueError):
            return False
        return isinstance(data, dict) and data.get("loggedIn") is True

    # --- the sign-in terminal

    def start(self) -> dict:
        """Run `claude auth login` in a fresh terminal (ending one already open)."""
        if reason := self.unavailable():
            raise RuntimeError(reason)
        self.cancel()
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / SIGNED_IN).unlink(missing_ok=True)
        master, slave = _open_terminal()
        try:
            proc = subprocess.Popen(
                [self._exe(), "auth", "login", "--claudeai"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=_environ(self._base, self.folder),
                cwd=self.folder,
                start_new_session=True,
                close_fds=True,
            )
        except OSError:
            os.close(master)
            raise
        finally:
            os.close(slave)
        timer = threading.Timer(SESSION_SECONDS, self._time_out, args=(proc,))
        timer.daemon = True
        with self._lock:
            self._proc, self._fd, self._output = proc, master, ""
            self._state, self._error, self._timer = "running", "", timer
        timer.start()
        threading.Thread(target=self._read, args=(proc, master), daemon=True).start()
        return self.snapshot()

    def _read(self, proc: subprocess.Popen, fd: int) -> None:
        """Collect the terminal's output until Claude Code exits. This thread owns fd and closes
        it at the end: closing it from another while this one reads blocks on macOS."""
        try:
            while True:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:  # the terminal closed with the process
                    break
                if not chunk:
                    break
                with self._lock:
                    if self._proc is not proc:
                        break
                    self._output = (self._output + chunk.decode("utf-8", "replace"))[-OUTPUT_LIMIT:]
            code = proc.wait()
            with self._lock:
                if self._proc is not proc:
                    return  # cancelled, timed out, or another sign-in started
                self._fd = None  # nothing left to type into, or for the time limit to end
                self._timer.cancel()
            signed_in = code == 0 and self._status()
            if signed_in:
                (self.folder / SIGNED_IN).write_text("", encoding="utf-8")
            with self._lock:
                if self._proc is not proc:
                    return
                self._state = "signed-in" if signed_in else "failed"
                if not signed_in:
                    self._error = "Claude Code didn't finish signing in: try again"
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def _time_out(self, proc: subprocess.Popen) -> None:
        """End proc's sign-in, still open at its time limit. A thread of its own does it, since
        the reader waits on an idle terminal for as long as it is idle."""
        with self._lock:
            if self._proc is proc:
                if self._fd is None:
                    return  # Claude Code finished in time: _read is asking whether it signed in
                self._proc = self._fd = None
                self._state = "failed"
                self._error = "The Claude sign-in timed out: start it again"
            proc.kill()  # nothing to do if it has ended
        proc.wait()

    def send(self, text: str) -> dict:
        """Type a line (the code Claude's sign-in page shows) into the terminal."""
        with self._lock:
            if self._state != "running" or self._fd is None:
                raise RuntimeError("no Claude sign-in is open: start one")
            os.write(self._fd, text.encode("utf-8") + b"\r")
        return self.snapshot()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self._state,
                "lines": screen_lines(self._output),
                "error": self._error,
                "connected": self.connected(),
            }

    def cancel(self) -> None:
        """End a sign-in that is open (its reader closes the terminal)."""
        with self._lock:
            proc, self._proc, self._fd = self._proc, None, None
            self._state = "idle"
            if self._timer is not None:
                self._timer.cancel()
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()

    def sign_out(self) -> None:
        """Sign Claude Code out of this folder, then delete the folder."""
        self.cancel()
        exe = self._exe()
        if exe and self.folder.is_dir():
            try:
                subprocess.run(
                    [exe, "auth", "logout"],
                    capture_output=True,
                    timeout=STATUS_TIMEOUT,
                    env=_environ(self._base, self.folder),
                    cwd=self.folder,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        shutil.rmtree(self.folder, ignore_errors=True)
