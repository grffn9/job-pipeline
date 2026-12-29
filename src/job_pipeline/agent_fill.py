"""`apply --agent-fill`: fill unreadable application forms with a locked-down browser agent.

Runs Claude Code with a Playwright MCP server attached to a visible browser, which for a fill is
one job-pipeline opened (fill.Shared), so the filled form stays open when the agent's run ends:
- --strict-mcp-config with only the Playwright MCP server
- Only Playwright browser tools allowed, with browser_evaluate and run-code tools denied; a
  run that only reads the form gets none that type, choose, upload or press keys
- --permission-mode dontAsk
- Reads the application form first so AI-rule checking and essay questions work
- Fills from the packet and applicant profile only, never submits: the browser blocks
  submitting a form while the agent runs (fill.Shared.no_submit)
- Opens public sites only: every request its browser makes goes through browser_proxy
- Stops on sign-in, account creation, CAPTCHA, or verification codes; in a terminal the person
  can clear one themselves in a browser on the agent's profile and resume (`wait_for_person`)
- Never touches EEO, demographic, diversity, voluntary self-id, or legal/attestation questions
"""

from __future__ import annotations

import json
import os
import re
import shutil
import textwrap
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import agent, browser_proxy, forms, redact
from .agent import AgentSpec
from .agent_spend import AgentSpend
from .applicant import Applicant
from .claude_login import ANSI
from .llm import LLMError

# The name mcp_config gives the Playwright server. Claude Code calls each of its tools
# mcp__<server>__<tool> (_mcp_tools), and a rule naming a tool any other way matches nothing.
MCP_SERVER = "playwright"

# Safe Playwright tools for reading and filling forms, as PLAYWRIGHT_MCP_VERSION names them
SAFE_BROWSER_TOOLS = (
    "browser_navigate",
    "browser_snapshot",
    "browser_click",
    "browser_type",
    "browser_select_option",
    "browser_hover",
    "browser_fill_form",
    "browser_file_upload",
    "browser_tabs",
    "browser_wait_for",
    "browser_press_key",
)

# The ones a run that only reads a form gets: none that type, choose, upload or press keys, as
# the page is untrusted text. Click stays, since many forms open from an Apply button.
READ_BROWSER_TOOLS = (
    "browser_navigate",
    "browser_snapshot",
    "browser_click",
    "browser_hover",
    "browser_tabs",
    "browser_wait_for",
)

DENIED_BROWSER_TOOLS = (
    "browser_evaluate",
    "browser_run_code_unsafe",
)

DENIED_TOOLS = (
    "Bash",
    "PowerShell",
    "REPL",
)

# How many times one fill hands a blocker to the person before it leaves the rest to them.
MAX_HANDOVERS = 3
# Answers to the resume question that stop instead (Enter, or anything else, resumes).
_STOP_ANSWERS = frozenset({"q", "quit", "stop", "n", "no"})

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\[.*?\])\s*```", re.DOTALL)
_CAPTCHA_ALERT_RE = re.compile(
    r"\b(captcha|turnstile|cloudflare|recaptcha|hcaptcha|bot check)\b", re.IGNORECASE
)
_SIGN_IN_ALERT_RE = re.compile(
    r"\b(sign|log)[- ]?in\b|\bcreate[- ](an\s+|your\s+)?account\b|\blogin\b", re.IGNORECASE
)
_CODE_ALERT_RE = re.compile(
    r"\b(verification|security|confirmation|one[- ]time|access)[- ]code\b", re.IGNORECASE
)
# The line both prompts tell the agent to report a blocker on: "STOPPED: <blocker>", at the
# start of a line (after spaces, a list bullet, the quote marks the prompts' examples carry, or
# markdown bold). Only this line is a blocker: a finished fill's report may say "login" or
# "security code" about a field it filled or left.
_STOPPED_RE = re.compile(
    r"^[ \t]*(?:[-*+>][ \t]+)?[\"'`*_]*stopped[*_]*[ \t]*:(?P<what>.*)$",
    re.IGNORECASE | re.MULTILINE,
)
# What a STOPPED line names that is none of a CAPTCHA, sign-in or code.
OTHER_BLOCKER = "a step for you to complete"
# What it names when Playwright MCP wasn't there: nothing on the page for the person to clear.
NO_TOOLS = "the browser tools not starting (run it again)"
_NO_TOOLS_RE = re.compile(r"\bbrowser tools?\b", re.IGNORECASE)
# What it names when browser_proxy refused the page: the agent would be refused it again.
NOT_PUBLIC = (
    "a page that isn't at a public address, which its browser doesn't open (open the job's link "
    "yourself to check it)"
)
_NOT_PUBLIC_RE = re.compile(r"\bnot at a public address\b", re.IGNORECASE)
# The blockers a person can't clear for the agent to go on.
NOT_CLEARABLE = (NO_TOOLS, NOT_PUBLIC)

# The line the fill prompt has the agent say what became of the resume on, and its answers. Only
# exactly ATTACHED or NO_RESUME_FIELD counts as said: anything else is UNKNOWN, so never ready.
ATTACHED, NOT_ATTACHED, NO_RESUME_FIELD = "attached", "not attached", "no field"
UNKNOWN = "unknown"
_RESUME_RE = re.compile(
    r"^[ \t]*(?:[-*+>][ \t]+)?[\"'`*_]*resume status[*_]*[ \t]*:(?P<status>.*)$",
    re.IGNORECASE | re.MULTILINE,
)

# The agent's report as the terminal shows it (report_lines): lines cut to REPORT_WIDTH, and a
# report over REPORT_LINES of them is read from REPORT_FILE, beside the agent's logs, instead.
REPORT_WIDTH = 74
REPORT_LINES = 40
REPORT_FILE = "report.txt"

# Milliseconds Claude Code waits for Playwright MCP to start, unless MCP_TIMEOUT is set: past
# its own 30 seconds, which npx on a busy computer outlasts, it runs without the browser tools.
MCP_START_MS = 90_000


# The @playwright/mcp release the browser agent runs. The Docker image installs this one
# (its PLAYWRIGHT_MCP_VERSION, which tests/test_deploy.py keeps equal to this) and the Chromium
# its playwright-core drives; elsewhere npx fetches this version once into its cache.
PLAYWRIGHT_MCP_VERSION = "0.0.87"
PLAYWRIGHT_MCP = "playwright-mcp"  # the command the package installs
# Chromium's own sandbox for the agent's browser: on passes --sandbox, off --no-sandbox, and
# unset leaves Playwright MCP's default (on Linux: off for chromium, on for chrome and msedge).
BROWSER_SANDBOX_VAR = "JOB_PIPELINE_BROWSER_SANDBOX"


def mcp_server(which: Callable[[str], str | None] | None = None) -> tuple[str, list[str]]:
    """The command that starts Playwright MCP, and its first arguments: an installed
    playwright-mcp when one is on PATH (the image's pinned install), else npx fetching the
    pinned PLAYWRIGHT_MCP_VERSION, never whatever release is newest."""
    if (which or shutil.which)(PLAYWRIGHT_MCP):
        return PLAYWRIGHT_MCP, []
    return "npx", ["--yes", f"@playwright/mcp@{PLAYWRIGHT_MCP_VERSION}"]


def mcp_config(
    browser_channel: str | None = None,
    user_data_dir: Path | str | None = None,
    visible: bool = True,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] | None = None,
    endpoint: str | None = None,
    config: Path | None = None,
) -> dict[str, Any]:
    """MCP configuration dict defining the Playwright MCP server (mcp_server), with
    BROWSER_SANDBOX_VAR's choice of Chromium's sandbox. With endpoint it attaches to the
    browser already open there (fill.Shared) and starts none, so no other option applies.
    config is the settings file that sends a browser it starts through browser_proxy
    (_own_browser)."""
    command, args = mcp_server(which)
    if endpoint:
        args += ["--cdp-endpoint", endpoint]
        return {"mcpServers": {MCP_SERVER: {"command": command, "args": args}}}
    if not visible:
        args.append("--headless")
    if browser_channel:
        args.extend(["--browser", str(browser_channel)])
    if user_data_dir:
        args.extend(["--user-data-dir", str(user_data_dir)])
    if config:
        args.extend(["--config", str(config)])
    env = os.environ if environ is None else environ
    sandbox = (env.get(BROWSER_SANDBOX_VAR) or "").strip().lower()
    if sandbox in ("on", "off"):
        args.append("--sandbox" if sandbox == "on" else "--no-sandbox")

    return {
        "mcpServers": {
            MCP_SERVER: {
                "command": command,
                "args": args,
            }
        }
    }


@contextmanager
def _own_browser(log_dir: Path) -> Iterator[Path]:
    """mcp_config's config for a browser the agent starts itself, which reaches public addresses
    only, while the block runs. A file, since npx on Windows is a batch file, which would take
    the < and > in browser_proxy.BYPASS for its own."""
    config = (log_dir / "playwright_config.json").resolve()
    with browser_proxy.running() as proxy:
        launch = {
            "proxy": {"server": proxy, "bypass": browser_proxy.BYPASS},
            "args": list(browser_proxy.BROWSER_ARGS),
        }
        cfg = {"browser": {"launchOptions": launch}}
        config.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        yield config


def _mcp_tools(names: tuple[str, ...]) -> list[str]:
    """The Playwright server's tools by the full names Claude Code's allow and deny rules match."""
    return [f"mcp__{MCP_SERVER}__{name}" for name in names]


def agent_fill_argv(spec: AgentSpec, mcp_config_path: Path, read_only: bool = False) -> list[str]:
    """argv for Claude Code configured with Playwright MCP and strictly locked down; read_only
    allows just READ_BROWSER_TOOLS and denies the rest of SAFE_BROWSER_TOOLS by name. Its reply
    comes as JSON, with what the run cost (agent.read_result)."""
    if spec.name != "claude":
        raise LLMError(f"--agent-fill runs Claude Code with Playwright MCP, not '{spec.name}'")

    exe = agent._exe("claude")
    model_flags = ["--model", spec.model] if spec.model else []
    allowed = READ_BROWSER_TOOLS if read_only else SAFE_BROWSER_TOOLS
    fill_only = tuple(tool for tool in SAFE_BROWSER_TOOLS if tool not in allowed)
    denied = [*_mcp_tools(DENIED_BROWSER_TOOLS + fill_only), *DENIED_TOOLS]
    disallowed_str = ",".join(denied)
    allowed_str = ",".join(_mcp_tools(allowed))

    return [
        exe,
        "-p",
        "--output-format",
        "json",
        "--no-session-persistence",
        "--restricted",
        "--strict-mcp-config",
        "--mcp-config",
        str(mcp_config_path),
        "--permission-mode",
        "dontAsk",
        "--tools",
        "",
        "--disallowedTools",
        disallowed_str,
        "--allowedTools",
        allowed_str,
        *model_flags,
    ]


def _resumed_note(blocker: str | None) -> str:
    """What a run after the person cleared blocker themselves is told: the page may now be past
    it, and the stop rule still holds if it isn't."""
    if not blocker:
        return ""
    return (
        f"\nThe applicant has just completed {blocker} themselves in this browser profile, so "
        "the page may now be past it. If it still shows a sign-in, login, account creation step, "
        "CAPTCHA, bot check, or verification code, stop again as the rules say: never try to get "
        "past one yourself.\n"
    )


# Both prompts' rule for a page browser_proxy refused, which a browser shows as one of these.
_PUBLIC_ONLY = """This browser opens public sites only. If the form's page, a page it redirects
   to or the frame holding the form says it is "not at a public address", or fails to load
   with ERR_TUNNEL_CONNECTION_FAILED, stop and report exactly:
   "STOPPED: not at a public address". Anything else on the page that doesn't load is harmless."""


# A run in a browser whose other tabs hold the forms filled before this one (fill.Shared).
_SHARED_NOTE = """
This browser has other tabs open, holding the applicant's other application forms. Before
anything else, open a new tab for this form: call browser_tabs with action "new" and the Apply
URL below as its url. Work only in that tab. Never navigate, fill, select or close another tab,
and leave yours open when you finish.
"""


def read_form_prompt(url: str, resumed: str | None = None) -> str:
    """Prompt for the browser agent to navigate to the application form and read its fields;
    resumed is the blocker the person cleared since the last run, if any."""
    return f"""You are a browser agent reading an application form for a candidate.
{_resumed_note(resumed)}
1. Navigate to: {url}
2. Take a snapshot of the page and inspect the form elements.
3. If you encounter any sign-in, login, account creation requirement, CAPTCHA, bot challenge,
   or verification code, stop immediately and report:
   "STOPPED: encountered <blocker description>"
   {_PUBLIC_ONLY}
4. Otherwise, extract all input fields, labels, questions, help text, whether each is required,
   choice options, and any rules mentioned on the page (especially regarding AI usage policies
   or instructions).
5. Only read the form: never type into a field, choose an option, upload a file or submit
   anything.
6. Output the extracted fields as a JSON code block in this exact schema:
```json
[
  {{
    "label": "Question or field label",
    "kind": "short" | "long" | "choice" | "file" | "other",
    "required": true | false,
    "key": "element-id-or-name-or-identifier",
    "description": "help text or question details if any",
    "options": ["Option 1", "Option 2"]
  }}
]
```
Also include any notes or instructions from the page text below the JSON block.
"""


def fill_form_prompt(
    url: str,
    person: Applicant,
    resume: Path,
    letter: Path | None = None,
    answers: str = "",
    resumed: str | None = None,
    shared: bool = False,
    references: str = "",
    references_doc: Path | None = None,
) -> str:
    """Prompt for browser agent to fill application form from profile and packet; resumed is
    the blocker the person cleared since the last run, if any; shared says the browser also
    holds the applicant's other forms, which the agent must leave alone; references is the people
    picked for this job (references.paste_text). With references_doc, those people as a file to
    upload, the prompt holds only its path: their contact details stay out of it."""
    auth_str = (
        "Yes" if person.authorized is True else "No" if person.authorized is False else "Not stated"
    )
    sponsorship_str = (
        "Yes"
        if person.sponsorship is True
        else "No"
        if person.sponsorship is False
        else "Not stated"
    )

    links_str = "\n".join(f"- {k}: {v}" for k, v in sorted(person.links.items())) or "None"
    letter_str = f"- Cover Letter: {letter.resolve()}" if letter else "- Cover Letter: None"
    answers_section = (
        f"\n### Drafted Essay Answers (paste these into matching essay questions):\n{answers}\n"
        if answers
        else ""
    )
    references_section = (
        "\n### References (use these only in fields that ask for references, in this order, and "
        f"leave blank any detail not given here):\n{references}\n"
        if references and references_doc is None
        else ""
    )
    references_str = (
        f"\n- References: {references_doc.resolve()} (upload it only to a field that asks for "
        "references as a file; leave any other field about references blank)"
        if references_doc
        else ""
    )

    return f"""You are a browser agent filling an application form for an applicant.
{_resumed_note(resumed)}{_SHARED_NOTE if shared else ""}
Apply URL: {url}

### Applicant Profile:
- First Name: {person.first_name}
- Last Name: {person.last_name}
- Full Name: {person.full_name}
- Email: {person.email}
- Phone: {person.phone or "Not provided"}
- Preferred Name: {person.preferred_name or "Not provided"}
- Location (where they live now): {person.location or "Not provided"}
- Current Company: {person.current_company or "Not provided"}
- Links:
{links_str}
- Work Authorization (legally authorized to work in the country): {auth_str}
- Visa Sponsorship (requires sponsorship now or in the future): {sponsorship_str}

### Application Packet Documents to Upload:
- Resume / CV: {resume.resolve()}
{letter_str}{references_str}
{answers_section}{references_section}

### STRICT OPERATIONAL RULES:
1. ONLY fill fields that directly correspond to applicant profile, packet documents, essays,
   or references.
2. NEVER submit the application! Do NOT click 'Submit', 'Apply', 'Send', 'Review and Submit',
   or any final submission button. Leave the page ready for the human applicant to review.
   This browser blocks submitting a form while you work: if a button does nothing, leave it,
   never look for another way to send the form, and say so in your report.
3. STOP IMMEDIATELY if you hit any sign-in, login, account creation step, CAPTCHA, bot check,
   or verification code. Report: "STOPPED: <blocker>" and do not attempt to bypass it.
   If you have no browser tools to use, report: "STOPPED: no browser tools".
   {_PUBLIC_ONLY}
4. NEVER touch, fill, or answer any voluntary self-identification, demographic, diversity,
   or EEO questions (gender, race, ethnicity, veteran status, disability status, pronouns).
5. NEVER answer any legal, attestation, acknowledgment, consent, or certification questions
   (e.g., certifying truthfulness, agreeing to terms, arbitration, background checks).
6. For work authorization questions: ONLY select an answer if the applicant profile states
   it explicitly above, and leave it blank if the profile says "Not stated". A question asking
   whether the applicant is authorized to work without the need for sponsorship is Yes only
   when Work Authorization is Yes and Visa Sponsorship is No, otherwise No; leave it blank
   when either of those says "Not stated". Leave blank any other question that combines two
   questions into one (such as authorization and sponsorship asked some other way, or
   relocation with work authorization).
7. Leave anything else not covered above untouched.

Navigate to the form, fill the appropriate fields, upload the resume (and any cover letter
or references listed above, where asked), fill any matching essay drafts, and report actions taken
and fields left for the applicant.
Keep the report short and in plain text: what you filled, then what you left, naming each required
field that is still empty. End it with one of these lines, exactly as written, for the resume:
"RESUME STATUS: attached" only if the page shows the file attached after your upload,
"RESUME STATUS: not attached" if the upload failed or you can't tell, or
"RESUME STATUS: no field" if the form asks for no resume.
"""


def _blocker(output: str) -> str | None:
    """What the agent stopped on, from the first "STOPPED:" line of its output (None without
    one): a CAPTCHA, a sign-in, a code, NO_TOOLS or NOT_PUBLIC when that line names one, else
    OTHER_BLOCKER.
    Words like "login" anywhere else in the output are the agent's report, not a stop."""
    stopped = _STOPPED_RE.search(output)
    if not stopped:
        return None
    what = stopped["what"]
    if _NO_TOOLS_RE.search(what):
        return NO_TOOLS
    if _NOT_PUBLIC_RE.search(what):
        return NOT_PUBLIC
    if _CAPTCHA_ALERT_RE.search(what):
        return "a CAPTCHA (a bot check for you to complete)"
    if _SIGN_IN_ALERT_RE.search(what):
        return "a sign-in or account step"
    if _CODE_ALERT_RE.search(what):
        return "a verification code"
    return OTHER_BLOCKER


def _plain(output: str) -> str:
    """output without terminal escape codes, control characters, or invisible and
    text-direction ones; a carriage return is a line break, so nothing overwrites a line."""
    text = ANSI.sub("", output.replace("\r\n", "\n").replace("\r", "\n"))
    return "\n".join(
        "".join(" " if ch.isspace() else ch for ch in line if ch.isspace() or ch.isprintable())
        for line in text.splitlines()
    )


def report_lines(output: str) -> list[str]:
    """The agent's report as plain text (_plain) to show the person, in lines of at most
    REPORT_WIDTH, runs of blank ones as one. The web page the agent read may have shaped it."""
    lines: list[str] = []
    for line in _plain(output).strip().splitlines():
        if line.strip():
            lines += textwrap.wrap(line, REPORT_WIDTH, break_on_hyphens=False)
        elif lines and lines[-1]:
            lines.append("")
    return lines


def _resume_status(output: str) -> str:
    """What the agent's report says became of the resume, from its "RESUME STATUS:" line: the
    worst when it has several, and UNKNOWN without one or with any other answer."""
    said = set()
    for match in _RESUME_RE.finditer(_plain(output)):
        status = match["status"].strip(" \"'`*_.").lower()
        if status.startswith(NOT_ATTACHED):
            return NOT_ATTACHED
        said.add(status)
    if len(said) == 1 and said <= {ATTACHED, NO_RESUME_FIELD}:
        return said.pop()
    return UNKNOWN


def _options(value: Any) -> list[str]:
    """A field's choices as the agent gave them: a list, or all of them in one piece of text,
    which is kept whole. Anything else (true, a number) names none."""
    if isinstance(value, str):
        value = [value.strip()] if value.strip() else []
    return [str(o) for o in value] if isinstance(value, list) else []


def _required(value: Any) -> bool:
    """Whether the agent said a field is required, also when it wrote the answer as text."""
    return str(value).strip().lower() in ("true", "yes", "required", "1")


def parse_form_response(output: str) -> tuple[list[forms.Field], str, str | None]:
    """Parse the agent's form-reading response into (fields, page_text, blocker)."""
    blocker = _blocker(output)
    fields: list[forms.Field] = []
    text = output

    match = _JSON_BLOCK_RE.search(output)
    if match:
        try:
            data = json.loads(match.group(1))
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and "label" in item:
                        desc = str(item.get("description") or "")
                        options = _options(item.get("options"))
                        if options and not desc:
                            desc = f"Options: {', '.join(options)}"
                        elif options:
                            desc = f"{desc} (Options: {', '.join(options)})"
                        fields.append(
                            forms.Field(
                                label=str(item.get("label") or ""),
                                kind=str(item.get("kind") or "short"),
                                required=_required(item.get("required")),
                                key=str(item.get("key") or ""),
                                description=desc,
                            )
                        )
        except (json.JSONDecodeError, ValueError):
            pass

    return fields, text, blocker


def _agent_env() -> dict[str, str]:
    """The environment an agent gets (agent.child_env), with time for Playwright MCP to start."""
    wait = (os.environ.get("MCP_TIMEOUT") or "").strip() or str(MCP_START_MS)
    return {**agent.child_env(), "MCP_TIMEOUT": wait}


@dataclass
class AgentFillResult:
    stopped: str | None
    output: str
    success: bool  # it ran to its end, with the resume attached or no field for one
    # What the report says became of the resume (_resume_status); "" for a run that didn't end
    # cleanly, which is what to tell the person instead.
    resume: str = ""


class ReadFailed(LLMError):
    """The browser agent ended with an error, so the form was never read. The message says why,
    without keys or server paths, as the page and notes.md show it."""


def _failure(res: agent.RunResult) -> str:
    """What to tell the person of a run that ended with an error, from its last line."""
    said = (redact.paths(redact.saved(_plain(text))) for text in (res.err, res.out))
    last = next(filter(None, map(agent.last_line, said)), "")
    return f"the browser agent exited with code {res.returncode}{last and ': ' + last}"


def read_form(
    url: str,
    spec: AgentSpec,
    log_dir: Path,
    browser_channel: str | None = None,
    user_data_dir: Path | str | None = None,
    timeout: float | None = 120,
    visible: bool = True,
    resumed: str | None = None,
    spend: AgentSpend | None = None,
) -> tuple[list[forms.Field], str, str | None]:
    """Run the browser agent to read the application form at url; visible False runs its
    browser headless (a server's read, with no screen to show it on), and resumed is the
    blocker the person cleared since the last run. What the run says it cost is kept in spend (a
    run on the account's own key), however it ended. ReadFailed when the agent ends with an
    error, unless it says it stopped on a blocker."""
    log_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = log_dir / "mcp_config.json"
    argv = agent_fill_argv(spec, cfg_file, read_only=True)
    prompt = read_form_prompt(url, resumed=resumed)
    run_log_dir = log_dir / "agent_read"

    with _own_browser(log_dir) as config:
        cfg = mcp_config(browser_channel, user_data_dir, visible=visible, config=config)
        cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        res = agent.run_headless(
            argv,
            prompt,
            cwd=log_dir,
            log_dir=run_log_dir,
            timeout=timeout,
            env=_agent_env(),
        )
    if spend is not None:
        spend.record(res.cost)
    if res.timed_out:
        return [], "", "timed out while reading the application form"

    fields, page_text, blocker = parse_form_response(res.out)
    if blocker is None and res.returncode != 0:
        raise ReadFailed(_failure(res))
    return fields, page_text, blocker


def _uploads(folder: Path, *docs: Path | None) -> list[Path | None]:
    """docs (None for one there isn't) copied into folder, emptied first, for the agent to
    upload: Playwright MCP refuses a file outside the folder the agent runs in, so it runs in this
    one, which holds nothing else of the packet's."""
    shutil.rmtree(folder, ignore_errors=True)  # an earlier run's
    folder.mkdir(parents=True, exist_ok=True)

    def copy(doc: Path) -> Path:
        return Path(shutil.copyfile(doc, folder / doc.name))

    return [copy(doc) if doc else None for doc in docs]


def run_agent_fill(
    url: str,
    person: Applicant,
    resume: Path,
    letter: Path | None,
    answers: str,
    spec: AgentSpec,
    log_dir: Path,
    browser_channel: str | None = None,
    user_data_dir: Path | str | None = None,
    timeout: float | None = 300,
    resumed: str | None = None,
    endpoint: str | None = None,
    idle: Callable[[], None] | None = None,
    spend: AgentSpend | None = None,
    references: str = "",
    references_doc: Path | None = None,
) -> AgentFillResult:
    """Run the browser agent to fill the application form from profile and packet (resumed:
    the blocker the person cleared since the last run), in a new tab of the browser open at
    endpoint (fill.Shared, whose listen is idle) when given, else in a browser of its own,
    which closes with the filled form as the run ends. What the run says it cost is kept in
    spend, as read_form keeps it."""
    log_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = log_dir / "mcp_config.json"
    argv = agent_fill_argv(spec, cfg_file)
    uploads = log_dir / "uploads"
    resume, letter, references_doc = _uploads(uploads, resume, letter, references_doc)
    prompt = fill_form_prompt(
        url,
        person,
        resume,
        letter=letter,
        answers=answers,
        resumed=resumed,
        shared=endpoint is not None,
        references=references,
        references_doc=references_doc,
    )
    run_log_dir = log_dir / "agent_fill"

    with nullcontext() if endpoint else _own_browser(log_dir) as config:
        cfg = mcp_config(browser_channel, user_data_dir, endpoint=endpoint, config=config)
        cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        res = agent.run_headless(
            argv,
            prompt,
            cwd=uploads,
            log_dir=run_log_dir,
            timeout=timeout,
            env=_agent_env(),
            **({"idle": idle} if idle else {}),
        )
    if spend is not None:
        spend.record(res.cost)
    if res.timed_out:
        return AgentFillResult(stopped="timed out", output=res.out, success=False)

    _, _, blocker = parse_form_response(res.out)
    if blocker is not None or res.returncode != 0:
        return AgentFillResult(stopped=blocker, output=res.out, success=False)
    resume_status = _resume_status(res.out)
    success = resume_status in (ATTACHED, NO_RESUME_FIELD)
    return AgentFillResult(None, res.out, success, resume_status)


def wait_for_person(
    url: str,
    blocker: str,
    open_browser: Callable[[str, Callable[[Any], None]], None],
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
) -> bool:
    """Hand a blocker the agent stopped on to the person: open_browser(url, until) shows the
    form in a browser on the agent's profile and closes it once until returns, which waits for
    the person to clear the blocker there themselves and answer in the terminal. True to run
    the agent again (Enter), False to stop (q, or the terminal closed). The agent never sees
    the sign-in, code or check: it is closed while the person works and runs again after."""
    say(f"    The page needs {blocker}. A browser opens on {url}: complete that step yourself")
    say("    there (sign in, enter the code, or finish the check), then come back here.")
    resume = False

    def until(page: Any) -> None:
        nonlocal resume
        try:
            answer = ask("    Press Enter to resume the fill, or type q and Enter to stop: ")
        except EOFError:  # no one at the terminal any more
            return
        resume = answer.strip().lower() not in _STOP_ANSWERS

    open_browser(url, until)
    return resume


# ---------------------------------------------------------------- the review's browser read

# The ui offers to read a form its board can't serve in a browser only when its server says so:
# it needs Claude Code, Playwright MCP (installed, or npx to fetch it) and a browser Playwright
# can start, which the Docker image has (docker-compose.yml turns it on).
BROWSER_AGENT_VAR = "JOB_PIPELINE_BROWSER_AGENT"


def unavailable(
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Why this server can't read application forms with the browser agent for the ui, or
    None when it can: BROWSER_AGENT_VAR is on, claude is on PATH, and playwright-mcp or npx
    is (mcp_server)."""
    env = os.environ if environ is None else environ
    if (env.get(BROWSER_AGENT_VAR) or "").strip().lower() != "on":
        return f"{BROWSER_AGENT_VAR} isn't on"
    if not which("claude"):
        return "'claude' isn't on PATH"
    if not which(PLAYWRIGHT_MCP) and not which("npx"):
        return f"neither '{PLAYWRIGHT_MCP}' nor 'npx' is on PATH"
    return None


def save_form(
    path: Path, fields: list[forms.Field], url: str = "", rule: str = "", text: str = ""
) -> None:
    """Keep a browser read of a job's application form at path (JSON, written whole), for the
    review to mark what the form asks for and an --agent-fill build to use (saved_read): its
    fields, the page it read, that page's text and any rule on applicants using AI it found."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "read": datetime.now().isoformat(timespec="seconds"),
        "url": url,
        "rule": rule,
        "text": text,
        "fields": [asdict(f) for f in fields],
    }
    part = path.with_name(f"{path.name}.part")
    part.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(part, path)


SAVED_READ_AGE = timedelta(days=1)  # how long an --agent-fill build uses a saved read


@dataclass(frozen=True)
class SavedRead:
    """A browser read save_form kept: what read_form returned, any AI rule, and when."""

    fields: list[forms.Field]
    text: str
    rule: str
    read: datetime


def saved_read(path: Path, url: str, now: datetime | None = None) -> SavedRead | None:
    """The browser read of the form at url kept at path, if it is from the last day; None
    otherwise. The url must match, since another database's job may have the same id."""
    fields = load_form(path)
    if not fields:
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    try:
        read = datetime.fromisoformat(str(data.get("read")))
        age = (now or datetime.now()) - read
    except (ValueError, TypeError):  # no date, or one with a time zone, which save_form never adds
        return None
    if data.get("url") != url or not timedelta(0) <= age <= SAVED_READ_AGE:
        return None
    return SavedRead(fields, str(data.get("text") or ""), str(data.get("rule") or ""), read)


def read_url(path: Path) -> str:
    """The page save_form's read at path was of; "" when there is none or it doesn't say."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("url") or "") if isinstance(data, dict) else ""


def load_form(path: Path) -> list[forms.Field] | None:
    """The fields save_form kept at path; None when there is no read there or it can't be
    read back."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    items = data.get("fields") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    fields = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("label"), str):
            return None
        fields.append(
            forms.Field(
                label=item["label"],
                kind=str(item.get("kind") or "short"),
                required=bool(item.get("required", False)),
                key=str(item.get("key") or ""),
                description=str(item.get("description") or ""),
            )
        )
    return fields
