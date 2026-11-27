"""What an apply run is doing, and the questions it asks the person, for the page that started it.

`job-pipeline apply --progress DIR` (the ui passes a folder of the run's own) writes STATUS in
DIR as it goes: the job it is on, the step in plain words, and each finished job's result.
When the agent asks the questions its prompt calls for, the run writes them there too, with
state "waiting", and waits for the page to save the person's answers in ANSWERS (answer), then
runs the agent again with them. The plain Progress reports nothing and never asks, as a run
from the terminal doesn't.

While it waits for answers the run gives the server's slot (ui.Slots) back, so one person who
walks away doesn't hold up every other account's runs: the server writes SLOT in DIR before the
run starts (lend), sees the "waiting" state and frees the slot. Once the round is answered,
skipped or timed out, the run says it wants a slot again (state "slot", step SLOT_STEP, the
round in "ask") and goes on only when the server grants that round in SLOT, as it takes its
turn behind the runs already waiting for one. A run with no SLOT file in DIR has nobody
lending its slot and goes straight on.

The server also counts up "beat" in SLOT every few seconds while it lends the run's slot. A
run waiting for its grant that sees no change for BEAT_WAIT knows the server stopped and
nobody is watching: it raises ServerGone, which ends that job, instead of waiting out SLOT_WAIT.

The agent never sees DIR: it runs in the job's packet folder.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

STATUS = "status.json"
ANSWERS = "answers.json"
SLOT = "slot.json"  # the server's grant of a slot back to the run after each question round
SLOT_STEP = "Waiting for a free slot"
ANSWER_WAIT = 30 * 60.0  # seconds a run waits for answers before it goes on without them
MAX_QUESTIONS = 12  # the prompts ask at most 4 per document; essays ask a few per question
MAX_QUESTION = 600  # characters of one question shown
MAX_ANSWER = 4000  # characters of one answer kept
SLOT_WAIT = 4 * 60 * 60.0  # seconds a run waits for its grant while the server is there
BEAT_EVERY = 15.0  # seconds between the server's beats in SLOT
BEAT_WAIT = 90.0  # seconds without a new beat before a waiting run takes the server as stopped
RETRIES = 40  # tries to replace a file another process is reading (Windows refuses meanwhile)
RETRY_WAIT = 0.05  # seconds between them


class ServerGone(Exception):
    """The server that lent the run its slot stopped beating, so no grant will come."""


class Progress:
    """Reports nothing and never asks: a run with nobody to answer."""

    can_ask = False
    server_gone = False  # set once the server that started the run has stopped

    def step(self, job_id: int, text: str) -> None:
        """job_id's build has moved on to text ("Tailoring your resume")."""

    def ask(self, job_id: int, kind: str, questions: list[str]) -> list[str] | None:
        """The person's answer to each question ("" where they gave none), or None when they
        skipped them or nobody answered in time."""
        return None

    def finished(self, job_id: int, state: str, message: str = "") -> None:
        """job_id's build ended: built, failed or skipped, and why."""


def _write(path: Path, data: dict) -> None:
    """Write JSON whole or not at all, so a reader never sees half of it. On Windows a file
    can't be replaced while the other side has it open to read, for a moment: that is tried
    again, RETRIES times; OSError if it never frees."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out)
        for tries_left in range(RETRIES, 0, -1):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if tries_left == 1:
                    raise
                time.sleep(RETRY_WAIT)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _load(path: Path) -> dict:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # missing, half-copied or not JSON
        return {}
    return found if isinstance(found, dict) else {}


def read(folder: Path) -> dict:
    """The run's STATUS as last written; {} before it writes one (or if it can't be read)."""
    return _load(Path(folder) / STATUS)


def answer(folder: Path, ask: int, answers: list[str] | None) -> None:
    """Save the person's answers to question round ask (None: they skipped the questions)."""
    data: dict = {"ask": ask, "skip": answers is None}
    if answers is not None:
        data["answers"] = [str(a)[:MAX_ANSWER] for a in answers]
    _write(Path(folder) / ANSWERS, data)


def lend(folder: Path) -> None:
    """The server's word, before the run starts, that it frees the run's slot while the run
    waits for answers and grants one back (grant) before the run goes on."""
    _write(Path(folder) / SLOT, {"grant": 0, "beat": 0})


def grant(folder: Path, ask: int, beat: int = 0) -> None:
    """The run may go on after question round ask (0: not yet): the server holds a slot for it
    again. beat is the server's count of beats so far, which each write must carry on from."""
    _write(Path(folder) / SLOT, {"grant": ask, "beat": beat})


class FileProgress(Progress):
    """Progress written to folder for the page, and questions answered through it."""

    can_ask = True

    def __init__(
        self,
        folder: Path,
        *,
        wait: float = ANSWER_WAIT,
        poll: float = 1.0,
        slot_wait: float = SLOT_WAIT,
        beat_wait: float = BEAT_WAIT,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.folder = Path(folder)
        self.wait = wait
        self.poll = poll
        self.slot_wait = slot_wait
        self.beat_wait = beat_wait
        self.server_gone = False
        self.clock = clock
        self.sleep = sleep
        self.status: dict = {"job": None, "step": "", "state": "running", "ask": 0,
                             "kind": "", "questions": [], "results": {}}  # fmt: skip

    def _save(self, **changes) -> None:
        """Write the status for the page; one that can't be written is only missed there,
        never a reason to stop the build."""
        self.status |= changes
        try:
            _write(self.folder / STATUS, self.status)
        except OSError as e:
            logging.getLogger(__name__).warning("couldn't write the run's status: %s", e)

    def step(self, job_id: int, text: str) -> None:
        self._save(job=job_id, step=text, state="running", kind="", questions=[])

    def finished(self, job_id: int, state: str, message: str = "") -> None:
        results = dict(self.status["results"])
        results[str(job_id)] = {"state": state, "message": message}
        self._save(results=results)

    def ask(self, job_id: int, kind: str, questions: list[str]) -> list[str] | None:
        asked = [str(q).strip()[:MAX_QUESTION] for q in questions if str(q).strip()]
        asked = asked[:MAX_QUESTIONS]
        if not asked:
            return []
        if self.server_gone:
            raise ServerGone("the server stopped")
        round_ = self.status["ask"] + 1
        (self.folder / ANSWERS).unlink(missing_ok=True)  # an earlier round's
        before = self.status["step"]
        self._save(job=job_id, state="waiting", ask=round_, kind=kind, questions=asked)
        deadline = self.clock() + self.wait
        got: list[str] | None = None
        while self.clock() < deadline:
            found = _load(self.folder / ANSWERS)
            if found.get("ask") == round_:
                if not found.get("skip"):
                    given = found.get("answers")
                    given = given if isinstance(given, list) else []
                    got = [a if isinstance(a, str) else "" for a in given[: len(asked)]]
                    got += [""] * (len(asked) - len(got))
                break
            self.sleep(self.poll)
        try:
            self._take_slot(job_id, round_)
        finally:
            self._save(job=job_id, step=before, state="running", kind="", questions=[])
        return got

    def _take_slot(self, job_id: int, round_: int) -> None:
        """Wait for the server to grant a slot after question round round_, when it lent this
        run's slot out (lend); at most slot_wait, then go on without it. ServerGone when the
        server's beat doesn't change for beat_wait."""
        if not (self.folder / SLOT).exists():
            return
        self._save(job=job_id, step=SLOT_STEP, state="slot", kind="", questions=[])
        start = self.clock()
        deadline = start + self.slot_wait
        last_beat, beat_seen = _load(self.folder / SLOT).get("beat"), start
        while (now := self.clock()) < deadline:
            slot = _load(self.folder / SLOT)
            granted = slot.get("grant")
            if isinstance(granted, int) and not isinstance(granted, bool) and granted >= round_:
                return
            if slot.get("beat") != last_beat:
                last_beat, beat_seen = slot.get("beat"), now
            elif now - beat_seen >= self.beat_wait:
                self.server_gone = True
                raise ServerGone("the server stopped")
            self.sleep(self.poll)
        logging.getLogger(__name__).warning("no slot was granted after questions; going on")
