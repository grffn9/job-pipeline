"""`apply --agent-fill`: fill unreadable application forms with a locked-down browser agent.

Runs Claude Code with a Playwright MCP server attached to a visible browser:
- --strict-mcp-config with only the Playwright MCP server
- Only Playwright browser tools allowed, with browser_evaluate and run-code tools denied
- --permission-mode dontAsk
- Reads the application form first so AI-rule checking and essay questions work
- Fills from the packet and applicant profile only, never submits
- Stops on sign-in, account creation, CAPTCHA, or verification codes
- Never touches EEO, demographic, diversity, voluntary self-id, or legal/attestation questions
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import agent, forms
from .agent import AgentSpec
from .applicant import Applicant
from .llm import LLMError

# Safe Playwright tools for reading and filling forms
SAFE_BROWSER_TOOLS = (
    "browser_navigate",
    "browser_snapshot",
    "browser_click",
    "browser_type",
    "browser_fill",
    "browser_select_option",
    "browser_check",
    "browser_uncheck",
    "browser_hover",
    "browser_file_upload",
    "browser_tabs",
    "browser_wait_for",
    "browser_press_key",
    "browser_scroll",
)

DENIED_TOOLS = (
    "browser_evaluate",
    "Bash",
    "PowerShell",
    "REPL",
)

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


def mcp_config(
    browser_channel: str | None = None,
    user_data_dir: Path | str | None = None,
    visible: bool = True,
) -> dict[str, Any]:
    """MCP configuration dict defining the Playwright MCP server."""
    args = ["--yes", "@playwright/mcp"]
    if not visible:
        args.append("--headless")
    if browser_channel:
        args.extend(["--browser", str(browser_channel)])
    if user_data_dir:
        args.extend(["--user-data-dir", str(user_data_dir)])

    return {
        "mcpServers": {
            "playwright": {
                "command": "npx",
                "args": args,
            }
        }
    }


def agent_fill_argv(spec: AgentSpec, mcp_config_path: Path) -> list[str]:
    """argv for Claude Code configured with Playwright MCP and strictly locked down."""
    if spec.name != "claude":
        raise LLMError(f"--agent-fill runs Claude Code with Playwright MCP, not '{spec.name}'")

    exe = agent._exe("claude")
    model_flags = ["--model", spec.model] if spec.model else []
    disallowed_str = ",".join(DENIED_TOOLS)
    allowed_str = ",".join(SAFE_BROWSER_TOOLS)

    return [
        exe,
        "-p",
        "--output-format",
        "text",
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


def read_form_prompt(url: str) -> str:
    """Prompt for the browser agent to navigate to the application form and read its fields."""
    return f"""You are a browser agent reading an application form for a candidate.

1. Navigate to: {url}
2. Take a snapshot of the page and inspect the form elements.
3. If you encounter any sign-in, login, account creation requirement, CAPTCHA, bot challenge,
   or verification code, stop immediately and report:
   "STOPPED: encountered <blocker description>"
4. Otherwise, extract all input fields, labels, questions, help text, whether each is required,
   choice options, and any rules mentioned on the page (especially regarding AI usage policies
   or instructions).
5. Output the extracted fields as a JSON code block in this exact schema:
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
) -> str:
    """Prompt for browser agent to fill application form from profile and packet."""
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

    return f"""You are a browser agent filling an application form for an applicant.

Apply URL: {url}

### Applicant Profile:
- First Name: {person.first_name}
- Last Name: {person.last_name}
- Full Name: {person.full_name}
- Email: {person.email}
- Phone: {person.phone or "Not provided"}
- Preferred Name: {person.preferred_name or "Not provided"}
- Links:
{links_str}
- Work Authorization (legally authorized to work in the country): {auth_str}
- Visa Sponsorship (requires sponsorship now or in the future): {sponsorship_str}

### Application Packet Documents to Upload:
- Resume / CV: {resume.resolve()}
{letter_str}
{answers_section}

### STRICT OPERATIONAL RULES:
1. ONLY fill fields that directly correspond to applicant profile, packet documents, or essays.
2. NEVER submit the application! Do NOT click 'Submit', 'Apply', 'Send', 'Review and Submit',
   or any final submission button. Leave the page ready for the human applicant to review.
3. STOP IMMEDIATELY if you hit any sign-in, login, account creation step, CAPTCHA, bot check,
   or verification code. Report: "STOPPED: <blocker>" and do not attempt to bypass it.
4. NEVER touch, fill, or answer any voluntary self-identification, demographic, diversity,
   or EEO questions (gender, race, ethnicity, veteran status, disability status, pronouns).
5. NEVER answer any legal, attestation, acknowledgment, consent, or certification questions
   (e.g., certifying truthfulness, agreeing to terms, arbitration, background checks).
6. For work authorization questions: ONLY select an answer if the applicant profile states
   it explicitly above. If the question combines authorization and sponsorship into one,
   or if the profile says "Not stated", leave it blank.
7. Leave anything else not covered above untouched.

Navigate to the form, fill the appropriate fields, upload the resume (and cover letter where
asked), fill any matching essay drafts, and report actions taken and fields left for the applicant.
"""


def parse_form_response(output: str) -> tuple[list[forms.Field], str, str | None]:
    """Parse the agent's form-reading response into (fields, page_text, blocker)."""
    low = output.lower()
    blocker = None
    if _CAPTCHA_ALERT_RE.search(low):
        blocker = "a CAPTCHA (a bot check for you to complete)"
    elif _SIGN_IN_ALERT_RE.search(low):
        blocker = "a sign-in or account step"
    elif _CODE_ALERT_RE.search(low):
        blocker = "a verification code"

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
                        options = [str(o) for o in item.get("options") or []]
                        if options and not desc:
                            desc = f"Options: {', '.join(options)}"
                        elif options:
                            desc = f"{desc} (Options: {', '.join(options)})"
                        fields.append(
                            forms.Field(
                                label=str(item.get("label") or ""),
                                kind=str(item.get("kind") or "short"),
                                required=bool(item.get("required", False)),
                                key=str(item.get("key") or ""),
                                description=desc,
                            )
                        )
        except (json.JSONDecodeError, ValueError):
            pass

    return fields, text, blocker


@dataclass
class AgentFillResult:
    stopped: str | None
    output: str
    success: bool


def read_form(
    url: str,
    spec: AgentSpec,
    log_dir: Path,
    browser_channel: str | None = None,
    user_data_dir: Path | str | None = None,
    timeout: float | None = 120,
    visible: bool = True,
) -> tuple[list[forms.Field], str, str | None]:
    """Run the browser agent to read the application form at url; visible False runs its
    browser headless (a server's read, with no screen to show it on)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = log_dir / "mcp_config.json"
    cfg = mcp_config(browser_channel=browser_channel, user_data_dir=user_data_dir, visible=visible)
    cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    argv = agent_fill_argv(spec, cfg_file)
    prompt = read_form_prompt(url)
    run_log_dir = log_dir / "agent_read"

    res = agent.run_headless(
        argv,
        prompt,
        cwd=log_dir,
        log_dir=run_log_dir,
        timeout=timeout,
    )
    if res.timed_out:
        return [], "", "timed out while reading the application form"

    return parse_form_response(res.out)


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
) -> AgentFillResult:
    """Run the browser agent to fill the application form from profile and packet."""
    log_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = log_dir / "mcp_config.json"
    cfg = mcp_config(browser_channel=browser_channel, user_data_dir=user_data_dir)
    cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    argv = agent_fill_argv(spec, cfg_file)
    prompt = fill_form_prompt(url, person, resume, letter=letter, answers=answers)
    run_log_dir = log_dir / "agent_fill"

    res = agent.run_headless(
        argv,
        prompt,
        cwd=log_dir,
        log_dir=run_log_dir,
        timeout=timeout,
    )
    if res.timed_out:
        return AgentFillResult(stopped="timed out", output=res.out, success=False)

    _, _, blocker = parse_form_response(res.out)
    success = (res.returncode == 0) and (blocker is None)
    return AgentFillResult(stopped=blocker, output=res.out, success=success)


# ---------------------------------------------------------------- the review's browser read

# The ui offers to read a form its board can't serve in a browser only when its server says so:
# it needs Claude Code, npx and a browser Playwright can start, which the Docker image lacks.
BROWSER_AGENT_VAR = "JOB_PIPELINE_BROWSER_AGENT"


def unavailable(
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Why this server can't read application forms with the browser agent for the ui, or
    None when it can: BROWSER_AGENT_VAR is on, and claude and npx are on PATH."""
    env = os.environ if environ is None else environ
    if (env.get(BROWSER_AGENT_VAR) or "").strip().lower() != "on":
        return f"{BROWSER_AGENT_VAR} isn't on"
    for name in ("claude", "npx"):
        if not which(name):
            return f"'{name}' isn't on PATH"
    return None


def save_form(path: Path, fields: list[forms.Field], url: str = "", rule: str = "") -> None:
    """Keep a browser read of a job's application form at path (JSON, written whole), for the
    review to mark what the form asks for: its fields, the page it read and any rule on
    applicants using AI it found."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "read": datetime.now().isoformat(timespec="seconds"),
        "url": url,
        "rule": rule,
        "fields": [asdict(f) for f in fields],
    }
    part = path.with_name(f"{path.name}.part")
    part.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(part, path)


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
