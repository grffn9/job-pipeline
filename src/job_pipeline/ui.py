"""job-pipeline ui: a local web page with every command and the job table, spreadsheet-style, an
Apply button per job that runs `job-pipeline apply <id>` in the background, and the setup survey
(onboarding.py) that asks a new user what they are looking for."""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import unquote

from . import accounts, apply, rank
from . import onboarding as survey
from .comp import Pay
from .db import MANUAL_SOURCE, DBError, JobDB, JobNotFound
from .llm import LLMError
from .models import STATUSES, Job
from .prefs import Prefs, PrefsError

# --- commands: what the page's Commands tab shows, read from the CLI's own parser ---


def commands(parser: argparse.ArgumentParser, prefix: str = "") -> list[dict]:
    """Every command the parser runs, nested ones by their full name ("prefs build-commute"),
    with its help, description, usage and arguments, in the parser's order. Read from the
    parser itself, so the page always matches the CLI."""
    out: list[dict] = []
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        helps = {a.dest: a.help or "" for a in action._choices_actions}
        for name, sub in action.choices.items():
            full = f"{prefix}{name}"
            if any(isinstance(a, argparse._SubParsersAction) for a in sub._actions):
                out += commands(sub, f"{full} ")  # a group: only its subcommands run
                continue
            out.append(
                {
                    "name": full,
                    "help": helps.get(name, ""),
                    "description": sub.description or "",
                    "usage": _usage(sub),
                    "example": f"uv run {parser.prog.split()[0]} {full}",
                    "arguments": [_argument(a) for a in sub._actions if not _is_help(a)],
                }
            )
    return out


def _is_help(action: argparse.Action) -> bool:
    return isinstance(action, argparse._HelpAction)


def _usage(parser: argparse.ArgumentParser) -> str:
    text = " ".join(parser.format_usage().split()).removeprefix("usage: ")
    return text.replace(" [-h]", "")


def _argument(action: argparse.Action) -> dict:
    positional = not action.option_strings
    takes_value = action.nargs != 0
    metavar = action.metavar or (action.dest if positional else action.dest.upper())
    long = [f for f in action.option_strings if f.startswith("--")]
    default = action.default
    if default is None or isinstance(default, bool) or default == argparse.SUPPRESS:
        default = None  # a switch's False says nothing; 0 is still shown
    elif not isinstance(default, (str, int, float, list)):
        default = str(default)
    return {
        "name": metavar if positional else (long or action.option_strings)[0],
        "flags": list(action.option_strings),
        "positional": positional,
        "metavar": str(metavar) if takes_value else "",
        "help": action.help or "",
        "default": default,
        "choices": [str(c) for c in action.choices] if action.choices else None,
    }


# --- the job table: every stored property of each job, best first, plus what list shows ---

# The spreadsheet's columns, in order: a row's key and its header.
COLUMNS = [
    {"key": key, "label": label}
    for key, label in (
        ("rank", "Rank"),
        ("id", "ID"),
        ("status", "Status"),
        ("category", "Category"),
        ("title", "Position"),
        ("company", "Company"),
        ("where", "Where"),
        ("pay", "Pay"),
        ("effort", "Effort"),
        ("workplace", "Workplace"),
        ("clearance", "Clearance"),
        ("deadline", "Deadline"),
        ("materials", "Materials"),
        ("essays", "Essays"),
        ("form_read", "Form read"),
        ("level", "Level"),
        ("locations", "Locations"),
        ("countries", "Countries"),
        ("url", "Link"),
        ("similar_to", "Similar to"),
        ("filtered", "Filtered out"),
        ("packet", "Packet"),
        ("submitted", "Submitted"),
        ("network", "Network"),
        ("interview", "Interview"),
        ("notes", "Notes"),
        ("learned_via", "Learned via"),
        ("source", "Source"),
        ("job_id", "Board job ID"),
        ("scan_date", "Found"),
        ("reason", "Classifier reason"),
        ("variants", "Variants"),
    )
]
_INTERNAL = ("title_key", "company_key")  # duplicate-check keys, not properties


def job_rows(rows: list[dict], prefs: Prefs, applications: Path) -> list[dict]:
    """rows (as JobDB.list gives them) in the prefs' rank order, as `list` shows them, each
    with every stored property plus: its rank, where (place and tier, and where_sort), pay as
    text (and pay_sort, its annual USD minimum), effort, the better job it is similar_to, why
    the prefs filter it out ("" when they keep it), and whether it can be applied or opened."""
    ranked = rank.rank_rows(rows, prefs)
    similar = rank.similar_to(ranked)
    out = []
    for n, row in enumerate(ranked, start=1):
        summary = rank.summary(row, prefs)
        verdict = rank.verdict(row, prefs)
        rec = {k: v for k, v in row.items() if k not in _INTERNAL}
        pay = _pay(row.get("pay"))
        usd = pay is not None and str(pay.currency).upper() == "USD"
        rec |= {
            "rank": n,
            "where": summary["where"],
            "where_sort": verdict.sort,  # lower suits you better, as the location rank key
            "pay": pay_text(pay),
            "pay_sort": pay.annual_min if usd and math.isfinite(pay.annual_min) else None,
            "effort": summary["effort"],
            "similar_to": similar.get(row["id"]),
            "filtered": "" if verdict.keep else verdict.reason or "filtered out",
            "can_apply": row.get("status") == "new",
            "can_open": packet_folder(row, applications) is not None,
        }
        out.append(rec)
    return out


def _pay(data) -> Pay | None:
    if not isinstance(data, dict):
        return None
    try:
        return Pay.from_dict(data)
    except (KeyError, TypeError, ValueError):
        return None


def _amount(value: float, symbol: str) -> str:
    text = f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"
    return f"{symbol}{text}"


def pay_text(pay: Pay | None) -> str:
    """A pay range as people write it: "$120,000–$150,000 USD/year + equity"; "" if unknown."""
    if pay is None or not (math.isfinite(pay.min) and math.isfinite(pay.max)):
        return ""
    currency = str(pay.currency or "").upper()
    symbol = "$" if currency == "USD" else ""
    span = _amount(pay.min, symbol)
    if pay.max != pay.min:
        span += f"–{_amount(pay.max, symbol)}"
    text = f"{span} {currency}/{pay.interval}".replace(" /", "/")
    if pay.has_equity:
        text += " + equity"
    if pay.location:
        text += f" ({pay.location})"
    return text


def packet_folder(row: dict, applications: Path) -> Path | None:
    """The job's packet folder when apply built one and it is still there; None otherwise, and
    for a stored name that isn't a plain folder name inside the applications folder."""
    name = str(row.get("packet") or "")
    if not name or Path(name).name != name or name in (".", ".."):
        return None
    folder = Path(applications) / name
    return folder if folder.is_dir() else None


# --- apply runs: what the Apply buttons start, one `job-pipeline apply` process at a time ---

Launch = Callable[[list[str], Path], int]  # (job-pipeline arguments, log file) -> exit code
LOG_TAIL = 64_000  # characters of a run's output the page shows


class Conflict(Exception):
    """A job asked for again while a run for it is still queued or building."""


def launch(
    args: list[str], log: Path, cwd: Path | None = None, environ: dict[str, str] | None = None
) -> int:
    """Run `job-pipeline <args>` as its own process, with no input and its output to log, the
    same as typing the command; returns its exit code. A file, never a pipe: a process the
    agent leaves behind could hold a pipe open forever."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    if environ:
        env.update(environ)
    argv = [sys.executable, "-m", "job_pipeline.cli", *args]
    with log.open("wb") as out:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT
        )
        return proc.wait()


class Runs:
    """The apply runs the page started, oldest first. They run one at a time in the order
    asked, as `job-pipeline apply` builds packets: each takes minutes and its own agent session."""

    def __init__(self, launch: Launch, log_dir: Path):
        self._launch = launch
        self._log_dir = Path(log_dir)
        self._lock = threading.Condition()
        self._runs: list[dict] = []
        self._queue: queue.Queue[dict] = queue.Queue()
        self._worker: threading.Thread | None = None

    def submit(self, ids: list[int], args: list[str]) -> dict:
        """Queue one run of `job-pipeline <args>` for these job ids. Conflict when one of them is
        queued or building already."""
        with self._lock:
            busy = sorted(set(ids) & self._active())
            if busy:
                which = ", ".join(f"#{i}" for i in busy)
                verb = "is" if len(busy) == 1 else "are"
                raise Conflict(f"{which} {verb} already queued or building")
            run = {
                "id": len(self._runs) + 1,
                "ids": list(ids),
                "args": list(args),
                "state": "queued",  # queued | running | done | failed
                "code": None,
                "error": "",
                "started": None,
                "ended": None,
                "log": None,
            }
            self._runs.append(run)
            self._queue.put(run)
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="ui-runs", daemon=True)
                self._worker.start()
            return self._view(run)

    def active_ids(self) -> set[int]:
        """The job ids of runs queued or building."""
        with self._lock:
            return self._active()

    def _active(self) -> set[int]:
        return {i for r in self._runs if r["state"] in ("queued", "running") for i in r["ids"]}

    def snapshot(self) -> list[dict]:
        """Every run, newest first, with the end of its output."""
        with self._lock:
            return [self._view(r) for r in reversed(self._runs)]

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until no run is queued or building; False if timeout passed first."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._active(), timeout)

    def _work(self) -> None:
        while True:
            run = self._queue.get()
            log = self._log_dir / f"{datetime.now():%Y%m%d-%H%M%S}-run{run['id']}.log"
            with self._lock:
                run |= {"state": "running", "started": time.time(), "log": log}
            code, error = None, ""
            try:
                self._log_dir.mkdir(parents=True, exist_ok=True)
                code = self._launch(run["args"], log)
            except Exception as e:  # noqa: BLE001 - shown on the page; the server keeps going
                error = f"couldn't run job-pipeline: {e}"
            with self._lock:
                state = "done" if code == 0 else "failed"
                run |= {"state": state, "code": code, "error": error, "ended": time.time()}
                self._lock.notify_all()

    @staticmethod
    def _view(run: dict) -> dict:
        view = dict(run, log=str(run["log"]) if run["log"] else None)
        output = ""
        if run["log"] is not None:
            try:
                output = Path(run["log"]).read_text(encoding="utf-8", errors="replace")
            except OSError:
                output = ""
        if run["error"]:
            output += ("\n" if output else "") + run["error"]
        view["output"] = output[-LOG_TAIL:]
        return view


# --- the scan run: `job-pipeline scan` triggered from the Jobs tab ---


class ScanRun:
    """A single background scan kicked off from the UI.  One at a time: a running scan must
    finish before a new one starts.  The UI polls /api/scan (GET) for progress."""

    def __init__(self, launch: Launch, log_dir: Path, base_args: list[str]):
        self._launch = launch
        self._log_dir = Path(log_dir)
        self._base_args = list(base_args)
        self._lock = threading.Condition()
        self._run: dict | None = None

    def start(self, companies: list[str]) -> dict:
        """Queue a selected-company scan. Return its current view if one is already running."""
        with self._lock:
            if self._run and self._run["state"] == "running":
                return self._view()
            log = self._log_dir / f"{datetime.now():%Y%m%d-%H%M%S}-scan.log"
            self._run = {
                "state": "running",
                "companies": list(companies),
                "started": time.time(),
                "ended": None,
                "code": None,
                "error": "",
                "log": log,
            }
            args = [*self._base_args, "--only", *companies]
            worker = threading.Thread(
                target=self._work, args=(self._run, args, log), name="ui-scan", daemon=True
            )
            worker.start()
            return self._view()

    def _work(self, run: dict, args: list[str], log: Path) -> None:
        code, error = None, ""
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            code = self._launch(args, log)
        except Exception as e:  # noqa: BLE001
            error = f"couldn't run scan: {e}"
        with self._lock:
            run |= {
                "state": "done" if code == 0 else "failed",
                "code": code,
                "error": error,
                "ended": time.time(),
            }
            self._lock.notify_all()

    def _view(self) -> dict:
        if self._run is None:
            return {"state": "idle"}
        v = {k: self._run[k] for k in ("state", "companies", "started", "ended", "code", "error")}
        try:
            v["output"] = Path(self._run["log"]).read_text(encoding="utf-8", errors="replace")[
                -LOG_TAIL:
            ]
        except OSError:
            v["output"] = self._run.get("error", "")
        return v

    def snapshot(self) -> dict:
        with self._lock:
            return self._view()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait for the current scan to finish; useful to the local-server tests."""
        with self._lock:
            return self._lock.wait_for(
                lambda: self._run is None or self._run["state"] != "running", timeout
            )


# --- the server: the page, its JSON API, and nothing reachable from another site ---

HOST = "127.0.0.1"  # this machine only: the page starts agents on it
DEFAULT_PORT = 8737
TOKEN_HEADER = "X-Job-Pipeline-Token"
MAX_BODY = 256_000  # a JSON request; an upload has its own limit, survey.UPLOAD_LIMIT
UPLOAD_PATH = "/api/onboarding/files/"  # + the upload step's id
STATIC = {  # path -> (file in ui_files, content type)
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/onboarding.js": ("onboarding.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


def _in_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="ui-background", daemon=True).start()


@dataclass
class App:
    """What the server works from; `job-pipeline ui` builds it from its flags (tests from fakes)."""

    commands: list[dict]
    open_db: Callable[[], JobDB]  # the job database, never created: opened for each request
    prefs: Callable[[], Prefs]  # read for each request, so a prefs change shows on refresh
    applications: Path
    apply_args: list[str]  # the flags every apply run gets after its ids
    runs: Runs
    onboarding: survey.Onboarding  # the setup survey's saved answers
    suggest: Callable[[dict], list[dict]]  # survey.suggest_basis(answers) -> companies
    pull: survey.Pull  # pulls the approved companies' jobs in the background
    opener: Callable[[str, Path], object] = apply.open_packet
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    database: str = ""  # shown on the page
    scan_run: ScanRun | None = None
    accounts: accounts.Accounts | None = None
    profiles: Path | None = None
    sessions: dict[str, dict] = field(default_factory=dict)
    # Job titles for fields with no built-in list: (fields) -> {field: [titles]}.
    suggest_titles: Callable[[list[str]], dict[str, list[str]]] | None = None
    # Commute tiers around a home ("City, ST 02108"): {"A": [...], "B": [...], "C": [...]}.
    draft_commute: Callable[[str], dict] | None = None
    background: Callable[[Callable[[], None]], None] = _in_thread  # tests run work in place
    _drafting: set = field(default_factory=set, init=False)  # (folder, home) drafts running
    _drafting_lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def apply_command(self) -> str:
        return " ".join(["job-pipeline", "apply", "ID", *(_shown(a) for a in self.apply_args)])

    def onboarding_for(self, user: dict | None) -> survey.Onboarding:
        """The signed-in user's profile survey; legacy callers retain the supplied store."""
        if user is None or self.profiles is None:
            return self.onboarding
        return survey.Onboarding(self.profiles / str(user["id"]) / "onboarding")


def _shown(arg: str) -> str:
    return f'"{arg}"' if not arg or any(c.isspace() for c in arg) else arg


class _Refused(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: App):
        super().__init__(address, Handler)
        self.app = app

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.server_address[1]}/"


def serve(app: App, port: int = DEFAULT_PORT) -> UIServer:
    """Listen on 127.0.0.1:port (0: any free port). The caller runs serve_forever()."""
    return UIServer((HOST, port), app)


class Handler(BaseHTTPRequestHandler):
    server: UIServer
    server_version = "job-pipeline-ui"
    sys_version = ""

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - the base class's name
        pass  # quiet: the terminal is for the apply runs' messages

    @property
    def app(self) -> App:
        return self.server.app

    def _origins(self) -> tuple[str, ...]:
        port = self.server.server_address[1]
        return (f"{HOST}:{port}", f"localhost:{port}")

    def do_GET(self) -> None:  # noqa: N802 - the base class's naming
        self._handle(self._get)

    def do_POST(self) -> None:  # noqa: N802
        self._handle(self._post)

    def _handle(self, route: Callable[[str], None]) -> None:
        try:
            # Every request must name this server: a site that points its own name at
            # 127.0.0.1 (DNS rebinding) then can't read the job list or the page's token.
            if (self.headers.get("Host") or "").strip().lower() not in self._origins():
                raise _Refused(HTTPStatus.FORBIDDEN, "unexpected Host header")
            route(self.path.split("?", 1)[0])
        except _Refused as e:
            self._json({"error": str(e)}, e.status)
        except survey.SurveyError as e:
            self._json({"error": str(e)}, HTTPStatus.BAD_REQUEST)
        except (DBError, PrefsError, survey.OnboardingError, accounts.AccountError, OSError) as e:
            self._json({"error": str(e)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _get(self, path: str) -> None:
        if path in STATIC:
            name, kind = STATIC[path]
            text = (resources.files("job_pipeline") / "ui_files" / name).read_text(encoding="utf-8")
            if name == "index.html":
                text = text.replace("{{TOKEN}}", self.app.token)
            self._send(text.encode("utf-8"), kind)
            return
        if path != "/api/auth/me":
            self._require_auth()
        if path == "/api/auth/me":
            user = self._user()
            self._json({"user": user, "authenticated": user is not None})
        elif path == "/api/commands":
            self._json({"commands": self.app.commands})
        elif path == "/api/jobs":
            self._json(self._jobs())
        elif path == "/api/runs":
            self._json({"runs": self.app.runs.snapshot()})
        elif path == "/api/onboarding":
            self._json(self._onboarding().view())
        elif path == "/api/onboarding/pull":
            self._json(self.app.pull.snapshot())
        elif path == "/api/scan":
            scan = self.app.scan_run
            self._json(scan.snapshot() if scan else {"state": "unavailable"})
        else:
            raise _Refused(HTTPStatus.NOT_FOUND, f"no such page: {path}")

    def _jobs(self) -> dict:
        store = self._onboarding()
        prefs = survey.prefs_for_answers(self.app.prefs(), store.answers(), store.commute())
        with self.app.open_db() as db:
            rows = db.list()
        return {
            "columns": COLUMNS,
            "jobs": job_rows(rows, prefs, self.app.applications),
            "statuses": list(STATUSES),
            "apply_command": self.app.apply_command(),
            "database": self.app.database,
        }

    def _post(self, path: str) -> None:
        self._check_caller()
        if path not in {"/api/auth/signup", "/api/auth/login"}:
            self._require_auth()
        if path.startswith(UPLOAD_PATH):
            self._json(self._upload(path.removeprefix(UPLOAD_PATH)))
            return
        body = self._body()
        if path == "/api/apply":
            self._json({"run": self._apply(body)}, HTTPStatus.ACCEPTED)
        elif path == "/api/open":
            self._open(body)
            self._json({"ok": True})
        elif path == "/api/onboarding/answer":
            step_id = self._step(body)
            view = self._onboarding().answer(step_id, body.get("value"))
            if step_id == "personal":
                self._draft_commute(self._onboarding())
            self._json(view)
        elif path == "/api/onboarding/skip":
            self._json(self._onboarding().skip(self._step(body)))
        elif path == "/api/auth/signup":
            self._json(self._signup(body), HTTPStatus.CREATED)
        elif path == "/api/auth/login":
            self._json(self._login(body))
        elif path == "/api/auth/logout":
            self._logout()
            self._json({"ok": True})
        elif path == "/api/onboarding/companies":
            self._json(self._suggest())
        elif path == "/api/onboarding/titles":
            self._json(self._titles())
        elif path == "/api/onboarding/pull":
            self._json(self._pull(), HTTPStatus.ACCEPTED)
        elif path == "/api/scan":
            self._json(self._scan(body), HTTPStatus.ACCEPTED)
        elif path == "/api/status":
            self._json(self._set_status(body))
        elif path == "/api/add":
            self._json(self._add_manual(body), HTTPStatus.CREATED)
        else:
            raise _Refused(HTTPStatus.NOT_FOUND, f"no such action: {path}")

    def _check_caller(self) -> None:
        """Only the page itself may start or open anything: it alone has the token, and a
        browser sends another site's Origin with its requests."""
        token = self.headers.get(TOKEN_HEADER) or ""
        if not hmac.compare_digest(token.encode(), self.app.token.encode()):
            raise _Refused(HTTPStatus.FORBIDDEN, "missing or wrong page token: reload the page")
        origin = self.headers.get("Origin")
        if origin is not None and origin not in [f"http://{o}" for o in self._origins()]:
            raise _Refused(HTTPStatus.FORBIDDEN, f"requests from {origin} are not allowed")

    def _require_auth(self) -> None:
        if self.app.accounts is not None and self._user() is None:
            raise _Refused(HTTPStatus.UNAUTHORIZED, "sign in first")

    def _user(self) -> dict | None:
        token = self._cookies().get("job_pipeline_session")
        return self.app.sessions.get(token) if token else None

    def _onboarding(self) -> survey.Onboarding:
        return self.app.onboarding_for(self._user())

    def _cookies(self) -> dict[str, str]:
        out = {}
        for item in (self.headers.get("Cookie") or "").split(";"):
            key, _, value = item.strip().partition("=")
            if key and value:
                out[key] = value
        return out

    def _session(self, user: dict) -> dict:
        token = secrets.token_urlsafe(32)
        self.app.sessions[token] = user
        self._set_cookie = f"job_pipeline_session={token}; HttpOnly; SameSite=Strict; Path=/"
        return {"user": user}

    def _signup(self, body) -> dict:
        if self.app.accounts is None or not isinstance(body, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, "account creation is unavailable")
        try:
            user = self.app.accounts.create(body.get("email"), body.get("password"))
        except accounts.AccountError as e:
            raise _Refused(HTTPStatus.BAD_REQUEST, str(e)) from None
        return self._session(user)

    def _login(self, body) -> dict:
        if self.app.accounts is None or not isinstance(body, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, "sign in is unavailable")
        try:
            user = self.app.accounts.authenticate(body.get("email"), body.get("password"))
        except accounts.AccountError as e:
            raise _Refused(HTTPStatus.UNAUTHORIZED, str(e)) from None
        return self._session(user)

    def _logout(self) -> None:
        token = self._cookies().get("job_pipeline_session")
        if token:
            self.app.sessions.pop(token, None)
        self._set_cookie = "job_pipeline_session=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/"

    def _body(self):
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind != "application/json":
            raise _Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send JSON")
        size = self._size(MAX_BODY)
        try:
            return json.loads(self.rfile.read(size) or b"null")
        except ValueError:
            raise _Refused(HTTPStatus.BAD_REQUEST, "not valid JSON") from None

    def _size(self, limit: int) -> int:
        """The request body's size from Content-Length, refused when over limit."""
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if size < 0:
            raise _Refused(HTTPStatus.BAD_REQUEST, "bad request size")
        if size > limit:
            raise _Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"too big: at most {limit} bytes")
        return size

    # --- the setup survey ---

    @staticmethod
    def _step(body) -> str:
        step_id = body.get("step") if isinstance(body, dict) else None
        if not isinstance(step_id, str):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"step": question id, ...}')
        return step_id

    def _upload(self, step_id: str) -> dict:
        """Save the request's bytes as an upload step's file: the raw file, not a form, with its
        name percent-encoded in X-File-Name."""
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if kind != "application/octet-stream":
            raise _Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send the file's bytes")
        survey.step(step_id)  # an unknown step is refused before anything is read
        data = self.rfile.read(self._size(survey.UPLOAD_LIMIT))
        name = unquote(self.headers.get("X-File-Name") or "")
        return self._onboarding().save_file(step_id, name, data)

    def _suggest(self) -> dict:
        """Ask the AI for companies from the saved fields, job titles, ranked company types
        and home, and keep them."""
        basis = survey.suggest_basis(self._onboarding().answers())
        if not basis["fields"] or not basis["titles"]:
            raise _Refused(HTTPStatus.CONFLICT, "answer the field and job title questions first")
        try:
            companies = self.app.suggest(basis)
        except LLMError as e:
            raise _Refused(HTTPStatus.BAD_GATEWAY, f"couldn't suggest companies: {e}") from None
        view = self._onboarding().save_suggestions(basis, companies)
        return {"suggested": view["suggested"]}

    def _titles(self) -> dict:
        """Job titles for each saved field: the built-in list, or titles an AI drafts (once) for
        a field the person added."""
        store = self._onboarding()
        fields = store.answers().get("fields") or []
        if not fields:
            raise _Refused(HTTPStatus.CONFLICT, "answer the field question first")
        drafted = store.view()["titles_suggested"]
        missing = [f for f in survey.needs_ai_titles(fields) if f not in drafted]
        if missing and self.app.suggest_titles is not None:
            try:
                new = self.app.suggest_titles(missing)
            except LLMError as e:
                raise _Refused(
                    HTTPStatus.BAD_GATEWAY, f"couldn't suggest job titles: {e}"
                ) from None
            drafted = store.save_titles(new)["titles_suggested"]
        return {"titles": survey.titles_for(fields, drafted), "titles_suggested": drafted}

    def _draft_commute(self, store: survey.Onboarding) -> None:
        """Draft commute tiers around the basics' home in the background, unless they are
        drafted (or being drafted) for that home already. The jobs table ranks by them."""
        draft = self.app.draft_commute
        answers = store.answers()
        place = survey.home(answers)
        saved = store.commute() or {}
        if draft is None or not place or (saved.get("home") == place and saved.get("tiers")):
            return
        key = (str(store.folder), place)
        with self.app._drafting_lock:
            if key in self.app._drafting:
                return
            self.app._drafting.add(key)
        query = survey.home(answers, with_zip=True)

        def work() -> None:
            try:
                store.save_commute(place, tiers=draft(query))
            except Exception as e:  # noqa: BLE001 - kept for the page; the home still ranks first
                store.save_commute(place, error=str(e) or type(e).__name__)
            finally:
                with self.app._drafting_lock:
                    self.app._drafting.discard(key)

        self.app.background(work)

    def _pull(self) -> dict:
        """Start pulling jobs from the companies kept ticked (the same list carries on)."""
        names = self._onboarding().selected_companies()
        if not names:
            raise _Refused(HTTPStatus.CONFLICT, "pick the companies to pull jobs from first")
        return self.app.pull.start(names)

    # --- apply and open ---

    def _apply(self, body) -> dict:
        """Queue `job-pipeline apply <ids>` for new jobs: one run, built in the order given."""
        ids = body.get("ids") if isinstance(body, dict) else None
        if not isinstance(ids, list) or not ids or not all(_is_id(i) for i in ids):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"ids": [job ids]}')
        ids = list(dict.fromkeys(ids))
        with self.app.open_db() as db:
            for job_id in ids:
                status = self._row(db, job_id)["status"]
                if status != "new":
                    raise _Refused(
                        HTTPStatus.CONFLICT,
                        f"#{job_id} is {status}, not new: only new jobs are built here",
                    )
        args = ["apply", *map(str, ids), *self.app.apply_args]
        try:
            return self.app.runs.submit(ids, args)
        except Conflict as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None

    def _open(self, body) -> None:
        """Open a job's apply page and packet folder on this computer, as `apply --open` does."""
        job_id = body.get("id") if isinstance(body, dict) else None
        if not _is_id(job_id):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job id}')
        with self.app.open_db() as db:
            row = self._row(db, job_id)
        folder = packet_folder(row, self.app.applications)
        if folder is None:
            raise _Refused(HTTPStatus.CONFLICT, f"#{job_id} has no packet folder")
        self.app.opener(str(row.get("url") or ""), folder)  # it opens web links only

    @staticmethod
    def _row(db: JobDB, job_id: int) -> dict:
        try:
            return db.get(job_id)
        except JobNotFound as e:
            raise _Refused(HTTPStatus.NOT_FOUND, str(e)) from None

    def _scan(self, body) -> dict:
        """Start a background scan for the given companies (empty = all)."""
        if self.app.scan_run is None:
            raise _Refused(HTTPStatus.SERVICE_UNAVAILABLE, "scan not available from the UI")
        companies = body.get("companies") if isinstance(body, dict) else None
        if companies is None:
            companies = self._onboarding().selected_companies()
        if not isinstance(companies, list):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"companies": [names]}')
        companies = list(dict.fromkeys(str(c).strip() for c in companies if str(c).strip()))
        if not companies:
            raise _Refused(HTTPStatus.CONFLICT, "pick the companies to scan in Setup first")
        return self.app.scan_run.start(companies)

    def _set_status(self, body) -> dict:
        """Update a job's status to any string the user picks (custom statuses supported)."""
        if not isinstance(body, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job_id, "status": "..."}')
        job_id = body.get("id")
        status = body.get("status")
        if not _is_id(job_id):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"id": job_id, "status": "..."}')
        if not isinstance(status, str) or not status.strip():
            raise _Refused(HTTPStatus.BAD_REQUEST, "status must be a non-empty string")
        try:
            with self.app.open_db() as db:
                db.update(job_id, status=status.strip())
        except (DBError, JobNotFound) as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None
        return {"ok": True, "id": job_id, "status": status.strip()}

    def _add_manual(self, body) -> dict:
        """Add a job manually from the UI: title + company required, url and notes optional."""
        if not isinstance(body, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, 'send {"title": "...", "company": "..."}')
        title = str(body.get("title") or "").strip()
        company = str(body.get("company") or "").strip()
        url = str(body.get("url") or "").strip()
        notes = str(body.get("notes") or "").strip()
        if not title or not company:
            raise _Refused(HTTPStatus.BAD_REQUEST, "title and company are required")
        job = Job(company=company, title=title, url=url, source=MANUAL_SOURCE)
        try:
            with self.app.open_db() as db:
                job_id, added = db.add_manual(job, date.today().isoformat())
                if notes:
                    db.update(job_id, notes=notes)
                row = db.get(job_id)
        except DBError as e:
            raise _Refused(HTTPStatus.CONFLICT, str(e)) from None
        prefs = self.app.prefs()
        rows = job_rows([row], prefs, self.app.applications)
        return {"job": rows[0] if rows else row, "added": added}

    def _json(self, data, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send(json.dumps(data).encode("utf-8"), "application/json", status)

    def _send(self, body: bytes, kind: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        cookie = getattr(self, "_set_cookie", None)
        if cookie:
            self.send_header("Set-Cookie", cookie)
            del self._set_cookie
        self.end_headers()
        self.wfile.write(body)


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
