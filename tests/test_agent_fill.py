"""Tests for apply --agent-fill: locked-down browser agent configuration, prompts, and execution."""

import dataclasses
import json
import sys
from datetime import timedelta
from http.client import HTTPConnection
from pathlib import Path

import pytest

from job_pipeline import agent, agent_fill, forms
from job_pipeline.agent_spend import AgentSpend
from job_pipeline.applicant import Applicant
from job_pipeline.llm import OWN_KEY_VAR, LLMError

ADA = Applicant(
    first_name="Ada",
    last_name="Lovelace",
    email="ada@example.com",
    phone="+1 802 555 0100",
    links={"linkedin": "https://linkedin.com/in/ada", "github": "https://github.com/ada"},
    authorized=True,
    sponsorship=False,
)
RESUME = Path("p/1_Acme_Engineer_Resume.docx")
LETTER = Path("p/1_Acme_Engineer_Cover_Letter.docx")


@pytest.fixture
def on_path(monkeypatch):
    """Every CLI resolves to a fake path, so tests never need claude installed."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: f"/bin/{name}")


@pytest.fixture
def documents(monkeypatch, tmp_path):
    """RESUME and LETTER as files, in tmp_path as the working folder."""
    monkeypatch.chdir(tmp_path)
    RESUME.parent.mkdir()
    for doc in (RESUME, LETTER):
        doc.write_bytes(b"docx")


# ---------------------------------------------------------------- mcp_config


NO_INSTALL = {"npx": "/bin/npx"}.get  # PATH with npx, but no playwright-mcp installed


def test_mcp_config_structures_playwright_mcp_server():
    cfg = agent_fill.mcp_config(environ={}, which=NO_INSTALL)
    server = cfg["mcpServers"]["playwright"]
    assert server["command"] == "npx"
    assert "--yes" in server["args"]
    # the pinned release, never whatever is newest when it runs
    assert f"@playwright/mcp@{agent_fill.PLAYWRIGHT_MCP_VERSION}" in server["args"]
    # Visible browser: does not pass --headless
    assert "--headless" not in server["args"]
    # Chromium's sandbox: Playwright MCP's own default unless the server chose
    assert not {"--sandbox", "--no-sandbox"} & set(server["args"])


def test_mcp_config_runs_an_installed_playwright_mcp_without_fetching_it():
    installed = {"playwright-mcp": "/usr/local/bin/playwright-mcp", "npx": "/bin/npx"}.get
    cfg = agent_fill.mcp_config(browser_channel="chromium", environ={}, which=installed)
    server = cfg["mcpServers"]["playwright"]
    assert server["command"] == "playwright-mcp"
    assert server["args"] == ["--browser", "chromium"]  # no npx, no download


@pytest.mark.parametrize(
    ("value", "flag"), [("on", "--sandbox"), (" OFF ", "--no-sandbox"), ("", None), ("x", None)]
)
def test_mcp_config_turns_chromiums_sandbox_on_or_off_as_the_server_says(value, flag):
    env = {agent_fill.BROWSER_SANDBOX_VAR: value}
    args = agent_fill.mcp_config(environ=env, which=NO_INSTALL)["mcpServers"]["playwright"]["args"]
    assert [a for a in args if a.endswith("sandbox")] == ([flag] if flag else [])


def test_mcp_config_includes_browser_and_user_data_dir(tmp_path):
    user_data = tmp_path / "browser-profile"
    cfg = agent_fill.mcp_config(browser_channel="chrome", user_data_dir=user_data, environ={})
    args = cfg["mcpServers"]["playwright"]["args"]
    assert "--browser" in args
    assert args[args.index("--browser") + 1] == "chrome"
    assert "--user-data-dir" in args
    assert args[args.index("--user-data-dir") + 1] == str(user_data)


@pytest.mark.parametrize("run", ["read", "fill"])
def test_a_browser_the_agent_starts_goes_through_the_public_only_proxy(
    on_path, documents, monkeypatch, tmp_path, run
):
    """While the agent runs, the proxy its browser was given refuses this computer."""
    seen = []

    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        mcp = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text("utf-8"))
        args = mcp["mcpServers"]["playwright"]["args"]
        config = json.loads(Path(args[args.index("--config") + 1]).read_text("utf-8"))
        launch = config["browser"]["launchOptions"]
        conn = HTTPConnection(launch["proxy"]["server"].removeprefix("http://"), timeout=10)
        conn.request("GET", "http://127.0.0.1/")
        status = conn.getresponse().status
        conn.close()
        seen.append((launch["proxy"]["bypass"], launch["args"], status))
        return agent.RunResult(0, False, "[]", "")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    url, spec = "https://example.com/apply", agent.AgentSpec("claude")
    if run == "read":
        agent_fill.read_form(url, spec, tmp_path / "logs")
    else:
        agent_fill.run_agent_fill(url, ADA, RESUME, None, "", spec, Path("logs"))
    switch = "--webrtc-ip-handling-policy=disable_non_proxied_udp"
    assert seen == [("<-loopback>", [switch], 403)]


def test_a_page_at_an_address_that_is_not_public_is_a_blocker_of_its_own(tmp_path):
    url = "https://example.com/apply"
    line = "STOPPED: not at a public address"
    for prompt in (
        agent_fill.read_form_prompt(url),
        agent_fill.fill_form_prompt(url, ADA, RESUME),
    ):
        assert f'"{line}"' in prompt and "ERR_TUNNEL_CONNECTION_FAILED" in prompt
    assert agent_fill.parse_form_response(line)[2] == agent_fill.NOT_PUBLIC
    assert "isn't at a public address" in agent_fill.NOT_PUBLIC


# ---------------------------------------------------------------- agent_fill_argv


def test_mcp_config_attaches_to_a_browser_that_is_already_open(tmp_path):
    cfg = agent_fill.mcp_config(
        browser_channel="chrome",
        user_data_dir=tmp_path,
        environ={"JOB_PIPELINE_BROWSER_SANDBOX": "on"},
        which=lambda name: "/bin/playwright-mcp",
        endpoint="ws://127.0.0.1:9/x",
    )
    server = cfg["mcpServers"]["playwright"]
    assert server["args"] == ["--cdp-endpoint", "ws://127.0.0.1:9/x"]


def test_fill_form_prompt_keeps_to_a_new_tab_in_a_shared_browser(tmp_path):
    person = Applicant("Ada", "Lovelace", "ada@example.com")
    url, resume = "https://jobs.example.com/apply", tmp_path / "r.docx"
    prompt = agent_fill.fill_form_prompt(url, person, resume, shared=True)
    assert 'call browser_tabs with action "new"' in prompt
    assert "Never navigate, fill, select or close another tab" in prompt
    assert "browser_tabs" not in agent_fill.fill_form_prompt(url, person, resume)


def test_agent_fill_argv_requires_claude(on_path, tmp_path):
    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text("{}", encoding="utf-8")
    with pytest.raises(LLMError, match="--agent-fill runs Claude Code with Playwright MCP"):
        agent_fill.agent_fill_argv(agent.AgentSpec("copilot"), cfg_file)


def test_agent_fill_argv_locks_down_claude(on_path, tmp_path):
    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text("{}", encoding="utf-8")
    argv = agent_fill.agent_fill_argv(agent.AgentSpec("claude"), cfg_file)

    # Strict MCP and permission mode
    assert "--strict-mcp-config" in argv
    assert "--mcp-config" in argv
    assert argv[argv.index("--mcp-config") + 1] == str(cfg_file)
    assert "--permission-mode" in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"

    # Restricted and no session persistence
    assert "--restricted" in argv
    assert "--no-session-persistence" in argv
    assert "-p" in argv

    # Built-in tools stripped
    assert "--tools" in argv
    assert argv[argv.index("--tools") + 1] == ""

    # browser_evaluate and run-code tools denied. Claude Code matches an MCP server's tool only
    # by its full name, mcp__<server>__<tool>; a bare browser_navigate allows nothing.
    assert "--disallowedTools" in argv
    disallowed = argv[argv.index("--disallowedTools") + 1].split(",")
    assert disallowed == [
        "mcp__playwright__browser_evaluate",
        "mcp__playwright__browser_run_code_unsafe",
        "Bash",
        "PowerShell",
        "REPL",
    ]

    # Only the safe Playwright browser tools allowed, by the names Claude Code gives them
    assert "--allowedTools" in argv
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    (server,) = agent_fill.mcp_config()["mcpServers"]
    assert allowed == [f"mcp__{server}__{tool}" for tool in agent_fill.SAFE_BROWSER_TOOLS]
    assert "mcp__playwright__browser_navigate" in allowed
    assert not set(allowed) & set(disallowed)


def test_agent_fill_argv_passes_model(on_path, tmp_path):
    cfg_file = tmp_path / "mcp.json"
    argv = agent_fill.agent_fill_argv(agent.AgentSpec("claude", "claude-3-7-sonnet"), cfg_file)
    assert "--model" in argv
    assert argv[argv.index("--model") + 1] == "claude-3-7-sonnet"


FILL_TOOLS = [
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
]
READ_TOOLS = [
    "browser_navigate",
    "browser_snapshot",
    "browser_click",
    "browser_hover",
    "browser_tabs",
    "browser_wait_for",
]


def _tool_flags(monkeypatch, run):
    """The tools run()'s agent is allowed and denied, as its command line names them."""
    seen = []

    def fake_run(argv, prompt, cwd, log_dir, timeout=None, env=None):
        seen.append(argv)
        return agent.RunResult(0, False, "[]", "")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    run()
    (argv,) = seen
    return [argv[argv.index(f) + 1].split(",") for f in ("--allowedTools", "--disallowedTools")]


def test_a_read_is_allowed_only_the_tools_that_read(on_path, monkeypatch, tmp_path):
    url, spec = "https://example.com/apply", agent.AgentSpec("claude")
    allowed, denied = _tool_flags(monkeypatch, lambda: agent_fill.read_form(url, spec, tmp_path))
    assert allowed == [f"mcp__playwright__{tool}" for tool in READ_TOOLS]
    # What only a fill may use is denied too, so no other allow rule can let it back in.
    fill_only = {f"mcp__playwright__{tool}" for tool in set(FILL_TOOLS) - set(READ_TOOLS)}
    assert fill_only <= set(denied)
    assert {"mcp__playwright__browser_evaluate", "Bash"} <= set(denied)
    assert not set(allowed) & set(denied)


def test_a_fill_is_allowed_the_tools_that_fill(on_path, documents, monkeypatch, tmp_path):
    person = Applicant("Ada", "Lovelace", "ada@example.com")
    url, spec = "https://example.com/apply", agent.AgentSpec("claude")
    allowed, denied = _tool_flags(
        monkeypatch,
        lambda: agent_fill.run_agent_fill(url, person, RESUME, None, "", spec, tmp_path),
    )
    assert allowed == [f"mcp__playwright__{tool}" for tool in FILL_TOOLS]
    assert not set(allowed) & set(denied)


# ---------------------------------------------------------------- prompts


def test_read_form_prompt_instructs_reading_and_stopping_on_blocker():
    prompt = agent_fill.read_form_prompt("https://example.com/apply")
    assert "https://example.com/apply" in prompt
    assert "JSON" in prompt
    assert "sign-in" in prompt.lower() or "login" in prompt.lower()
    assert "captcha" in prompt.lower()
    assert "never type into a field" in prompt.lower()


def test_fill_form_prompt_includes_profile_packet_and_safety_rules():
    prompt = agent_fill.fill_form_prompt(
        "https://example.com/apply",
        ADA,
        RESUME,
        LETTER,
        answers="### Why Acme?\nBecause I love engineering.",
    )
    assert "https://example.com/apply" in prompt
    assert "Ada" in prompt
    assert "Lovelace" in prompt
    assert "ada@example.com" in prompt
    assert "+1 802 555 0100" in prompt
    assert "https://linkedin.com/in/ada" in prompt
    assert str(RESUME) in prompt
    assert str(LETTER) in prompt
    assert "Why Acme?" in prompt

    # Safety rules
    low = prompt.lower()
    assert "never submit" in low or "do not submit" in low or "stop before submit" in low
    assert "captcha" in low
    assert "sign-in" in low or "log in" in low or "account" in low
    assert "eeo" in low or "demographic" in low or "voluntary" in low
    assert "legal" in low or "attestation" in low or "certification" in low


def test_fill_form_prompt_lists_location_and_current_company():
    person = dataclasses.replace(ADA, location="Burlington, VT", current_company="Initech")
    prompt = agent_fill.fill_form_prompt("https://example.com/apply", person, RESUME)
    assert "- Location (where they live now): Burlington, VT" in prompt
    assert "- Current Company: Initech" in prompt


def test_fill_form_prompt_says_not_provided_without_location_or_company():
    prompt = agent_fill.fill_form_prompt("https://example.com/apply", ADA, RESUME)
    assert "- Location (where they live now): Not provided" in prompt
    assert "- Current Company: Not provided" in prompt


def _rule_6(prompt: str) -> str:
    return " ".join(prompt.split("\n6. ", 1)[1].split("\n7. ", 1)[0].split())


def test_fill_form_prompt_answers_authorized_without_sponsorship_from_both_answers():
    prompt = agent_fill.fill_form_prompt("https://example.com/apply", ADA, RESUME)
    rule = _rule_6(prompt)
    assert "authorized to work without the need for sponsorship is Yes only when" in rule
    assert "Work Authorization is Yes and Visa Sponsorship is No, otherwise No" in rule
    assert 'leave it blank when either of those says "Not stated"' in rule
    assert "Leave blank any other question that combines two questions into one" in rule
    # The two answers it reads are both in the profile section.
    assert "- Work Authorization (legally authorized to work in the country): Yes" in prompt
    assert "- Visa Sponsorship (requires sponsorship now or in the future): No" in prompt


def test_fill_form_prompt_shows_an_unstated_sponsorship_answer_as_not_stated():
    person = dataclasses.replace(ADA, sponsorship=None)
    prompt = agent_fill.fill_form_prompt("https://example.com/apply", person, RESUME)
    assert "- Visa Sponsorship (requires sponsorship now or in the future): Not stated" in prompt


# ---------------------------------------------------------------- parse_form_response


def test_parse_form_response_extracts_fields_and_text():
    output = """Here are the application form questions from the page:
```json
[
  {"label": "Full Name", "kind": "short", "required": true, "key": "name"},
  {"label": "Resume", "kind": "file", "required": true, "key": "resume"},
  {
    "label": "Why do you want to work here?",
    "kind": "long",
    "required": true,
    "key": "q1",
    "description": "Tell us your story"
  },
  {
    "label": "Do you need visa sponsorship?",
    "kind": "choice",
    "required": true,
    "key": "q2",
    "options": ["Yes", "No"]
  }
]
```
The page also notes: Do not use generative AI to write your application.
"""
    fields, text, blocker = agent_fill.parse_form_response(output)
    assert blocker is None
    assert len(fields) == 4
    assert fields[0].label == "Full Name"
    assert fields[0].kind == "short"
    assert fields[1].kind == "file"
    assert fields[2].label == "Why do you want to work here?"
    assert forms.is_essay(fields[2])
    assert "Yes, No" in fields[3].description
    assert "generative AI" in text


def _parsed(**answer) -> forms.Field:
    """The one field of an agent's answer that gives it these values."""
    item = json.dumps([{"label": "Can you travel?", "kind": "choice", **answer}])
    [field], _, _ = agent_fill.parse_form_response(f"```json\n{item}\n```")
    return field


@pytest.mark.parametrize(
    ("options", "description"),
    [
        (True, ""),
        (3, ""),
        ("", ""),
        ("Yes, No", "Options: Yes, No"),
        (["Yes", "No"], "Options: Yes, No"),
    ],
)
def test_parse_form_response_takes_options_that_are_not_a_list(options, description):
    assert _parsed(options=options).description == description


@pytest.mark.parametrize(
    ("said", "required"),
    [
        ("false", False),
        ("No", False),
        ("optional", False),
        (None, False),
        (False, False),
        ("true", True),
        ("Yes", True),
        (True, True),
    ],
)
def test_parse_form_response_reads_required_written_as_text(said, required):
    assert _parsed(required=said).required is required


def test_parse_form_response_detects_blockers():
    output = "Stopped: encountered a sign-in or account creation step required to apply."
    fields, text, blocker = agent_fill.parse_form_response(output)
    assert blocker == "a sign-in or account step"

    output_captcha = "Stopped: encountered a CAPTCHA challenge on the page."
    _, _, blocker_c = agent_fill.parse_form_response(output_captcha)
    assert blocker_c == "a CAPTCHA (a bot check for you to complete)"


@pytest.mark.parametrize(
    ("line", "blocker"),
    [
        (
            "STOPPED: encountered a Cloudflare bot check",
            "a CAPTCHA (a bot check for you to complete)",
        ),
        ("stopped: the page asks me to log in", "a sign-in or account step"),
        ("Stopped: create an account to continue", "a sign-in or account step"),
        ("STOPPED: a security code was emailed", "a verification code"),
        ('  "STOPPED: encountered a reCAPTCHA"', "a CAPTCHA (a bot check for you to complete)"),
        ("- STOPPED: sign-in required", "a sign-in or account step"),
        ("**STOPPED:** login wall", "a sign-in or account step"),
    ],
)
def test_parse_form_response_classifies_only_the_stopped_line(line, blocker):
    output = f"I opened the form.\n{line}\nNothing else was filled."
    assert agent_fill.parse_form_response(output)[2] == blocker


def test_parse_form_response_classifies_the_stopped_line_not_the_report():
    # The report mentions a login field; the STOPPED line names a code, and that is the stop.
    output = (
        "Filled the login email field.\n"
        "STOPPED: the next page asks for a verification code sent to the applicant."
    )
    assert agent_fill.parse_form_response(output)[2] == "a verification code"


def test_parse_form_response_counts_any_other_stopped_line_as_a_blocker():
    output = "Uploaded the resume.\nSTOPPED: the page shows a payment step I may not continue."
    assert agent_fill.parse_form_response(output)[2] == agent_fill.OTHER_BLOCKER


@pytest.mark.parametrize(
    "report",
    [
        "Filled name and email. Left the login email field for you.",
        "Filled every field. The page says to sign in later to track your application.",
        "Done. The site is protected by Cloudflare; no check was shown.",
        "Left the security code question (a background-check consent) for the applicant.",
        'The rules say to report "STOPPED: <blocker>" on a blocker; there was none.',
    ],
)
def test_parse_form_response_ignores_blocker_words_outside_a_stopped_line(report):
    assert agent_fill.parse_form_response(report)[2] is None


def test_run_agent_fill_succeeds_when_its_report_mentions_a_login(
    on_path, documents, monkeypatch, tmp_path
):
    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        out = "Filled name and email. Left the login email field.\nRESUME STATUS: attached"
        return agent.RunResult(returncode=0, timed_out=False, out=out, err="")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    res = agent_fill.run_agent_fill(
        "https://example.com/apply",
        ADA,
        RESUME,
        letter=None,
        answers="",
        spec=agent.AgentSpec("claude"),
        log_dir=tmp_path,
    )
    assert res.success is True
    assert res.stopped is None


# ---------------------------------------------------------------- execution runners


def test_read_form_runs_agent_and_parses_fields(on_path, monkeypatch, tmp_path):
    fake_json = json.dumps(
        [
            {"label": "Email", "kind": "short", "required": True, "key": "email"},
            {"label": "Why us?", "kind": "long", "required": True, "key": "essay"},
        ]
    )
    fake_output = f"```json\n{fake_json}\n```\nApply freely."

    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        assert "--strict-mcp-config" in argv
        assert "--permission-mode" in argv
        assert "https://example.com/apply" in prompt
        return agent.RunResult(returncode=0, timed_out=False, out=fake_output, err="")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    fields, text, blocker = agent_fill.read_form(
        "https://example.com/apply",
        agent.AgentSpec("claude"),
        log_dir=tmp_path,
    )
    assert blocker is None
    assert len(fields) == 2
    assert fields[0].label == "Email"
    assert fields[1].label == "Why us?"
    assert forms.is_essay(fields[1])


def test_read_form_detects_blocker(on_path, monkeypatch, tmp_path):
    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        return agent.RunResult(
            returncode=0, timed_out=False, out="STOPPED: encountered a sign-in step", err=""
        )

    monkeypatch.setattr(agent, "run_headless", fake_run)
    fields, text, blocker = agent_fill.read_form(
        "https://example.com/apply",
        agent.AgentSpec("claude"),
        log_dir=tmp_path,
    )
    assert blocker == "a sign-in or account step"


def _read_ending(monkeypatch, tmp_path, returncode, out="", err=""):
    """read_form with an agent that ends with returncode, having said out and err."""
    res = agent.RunResult(returncode=returncode, timed_out=False, out=out, err=err)
    monkeypatch.setattr(agent, "run_headless", lambda *a, **kw: res)
    return agent_fill.read_form(
        "https://example.com/apply", agent.AgentSpec("claude"), log_dir=tmp_path
    )


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ({"out": "Invalid API key\n"}, "exited with code 1: Invalid API key"),
        ({"out": "Reading.\n", "err": "Credit balance is too low"}, "Credit balance is too low"),
        ({"out": '```json\n[{"label": "Email"}]\n```\nAPI Error: 529'}, "API Error: 529"),
        ({}, "exited with code 1"),
    ],
)
def test_read_form_reports_an_agent_that_ends_with_an_error(
    on_path, monkeypatch, tmp_path, said, why
):
    with pytest.raises(LLMError) as e:
        _read_ending(monkeypatch, tmp_path, 1, **said)
    assert str(e.value).startswith("the browser agent exited") and str(e.value).endswith(why)


def test_a_failed_reads_message_has_no_keys_paths_or_escape_codes(on_path, monkeypatch, tmp_path):
    key = "sk-ant-" + "a1B2" * 10
    said = f"\x1b[31mCan't use {key} from /srv/app/private/settings.json\x1b[0m"
    with pytest.raises(LLMError) as e:
        _read_ending(monkeypatch, tmp_path, 1, err=said)
    assert str(e.value).endswith("code 1: Can't use [key] from settings.json")


def test_a_read_that_stopped_on_a_blocker_says_so_whatever_its_exit_code(
    on_path, monkeypatch, tmp_path
):
    _, _, blocker = _read_ending(monkeypatch, tmp_path, 1, out="STOPPED: sign-in required")
    assert blocker == "a sign-in or account step"


def _claude_that_says(monkeypatch, reply, cost, returncode=0):
    """The browser agent as a real process that answers as Claude Code does in the format its
    argv asks for: its reply alone as text, or its JSON result, which also says what it cost."""
    real = agent_fill.agent_fill_argv
    code = (
        "import json, sys; reply, cost, exit_code, kind = json.loads(sys.argv[1]);"
        "said = {'type': 'result', 'result': reply, 'total_cost_usd': cost};"
        "sys.stdin.read(); print(json.dumps(said) if kind == 'json' else reply);"
        "sys.exit(exit_code)"
    )

    def argv(*a, **kw):
        flags = real(*a, **kw)
        kind = flags[flags.index("--output-format") + 1]
        given = json.dumps([reply, cost, returncode, kind])
        return [sys.executable, "-c", code, given, "--output-format", kind]

    monkeypatch.setattr(agent_fill, "agent_fill_argv", argv)


def _own_key_spend(tmp_path):
    env = {OWN_KEY_VAR: "1", "ANTHROPIC_API_KEY": "sk-ant-test-key"}
    spend = AgentSpend.for_run(tmp_path / "ledger" / "ai-usage.jsonl", env)
    assert spend is not None
    return spend


READ_REPLY = 'Read it.\n```json\n[{"label": "Email", "required": true}]\n```\nApply freely.'


@pytest.mark.parametrize(
    ("reply", "code", "fields", "blocker", "fails"),
    [
        (READ_REPLY, 0, ["Email"], None, None),
        ("Looked.\nSTOPPED: encountered a CAPTCHA", 0, [], "a CAPTCHA", None),
        ("Looked.\nInvalid API key", 1, [], None, "exited with code 1: Invalid API key"),
    ],
)
def test_a_form_reads_cost_is_kept_however_it_ends(
    on_path, monkeypatch, tmp_path, reply, code, fields, blocker, fails
):
    _claude_that_says(monkeypatch, reply, 0.35, code)
    spend = _own_key_spend(tmp_path)
    args = ("https://example.com/apply", agent.AgentSpec("claude"), tmp_path / "logs")
    if fails:
        with pytest.raises(agent_fill.ReadFailed) as e:
            agent_fill.read_form(*args, spend=spend)
        assert str(e.value) == f"the browser agent {fails}"  # the reply's last line, not JSON's
    else:
        found, text, stopped = agent_fill.read_form(*args, spend=spend)
        assert [f.label for f in found] == fields
        assert text.strip() == reply  # what the AI rule is looked for in
        assert (stopped or "").startswith(blocker or "") and bool(stopped) == bool(blocker)
    [entry] = spend.ledger.entries()
    assert (entry["account"], entry["usd"]) == ("claude-api", 0.35)
    assert set(entry) == {"t", "kind", "account", "backend", "usd"}  # never the page or prompt


def test_a_form_read_that_timed_out_keeps_the_cost_it_reported(on_path, monkeypatch, tmp_path):
    ran = [agent.RunResult(None, True, "", "", cost) for cost in (0.2, None)]
    monkeypatch.setattr(agent, "run_headless", lambda *a, **kw: ran.pop(0))
    spend = _own_key_spend(tmp_path)
    for _ in range(2):
        _, _, blocker = agent_fill.read_form(
            "https://example.com/apply", agent.AgentSpec("claude"), tmp_path, spend=spend
        )
        assert blocker.startswith("timed out")
    assert [e["usd"] for e in spend.ledger.entries()] == [0.2]


def test_a_forms_fill_keeps_its_cost_too(on_path, documents, monkeypatch, tmp_path):
    _claude_that_says(monkeypatch, "Filled the name.\nRESUME STATUS: attached", 0.6)
    spend = _own_key_spend(tmp_path)
    res = agent_fill.run_agent_fill(
        "https://example.com/apply", ADA, RESUME, None, "", agent.AgentSpec("claude"),
        tmp_path / "logs", spend=spend,
    )  # fmt: skip
    assert res.success and res.output.splitlines()[0] == "Filled the name."
    assert spend.ledger.spent("claude-api", 3600) == 0.6


def test_run_agent_fill_executes_and_reports_success(on_path, documents, monkeypatch, tmp_path):
    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        assert "--strict-mcp-config" in argv
        assert "Ada" in prompt
        assert "Lovelace" in prompt
        return agent.RunResult(
            returncode=0,
            timed_out=False,
            out="Filled name and email. Left legal questions.\nRESUME STATUS: attached",
            err="",
        )

    monkeypatch.setattr(agent, "run_headless", fake_run)
    res = agent_fill.run_agent_fill(
        "https://example.com/apply",
        ADA,
        RESUME,
        letter=LETTER,
        answers="Draft answer",
        spec=agent.AgentSpec("claude"),
        log_dir=tmp_path,
    )
    assert res.success is True
    assert res.stopped is None
    assert "Filled name" in res.output


def test_run_agent_fill_puts_the_documents_and_nothing_else_where_the_agent_can_upload(
    on_path, monkeypatch, tmp_path
):
    """Playwright MCP uploads only files under the folder the agent runs in."""
    packet = tmp_path / "packet"
    work, uploads = packet / ".work", packet / ".work" / "uploads"
    uploads.mkdir(parents=True)
    (uploads / "Old_Resume.docx").write_bytes(b"an earlier build's")
    resume, letter = packet / "Ada_Resume.docx", packet / "Ada_Cover_Letter.docx"
    resume.write_bytes(b"resume")
    letter.write_bytes(b"letter")
    runs = []

    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        runs.append((cwd, prompt, {p.name: p.read_bytes() for p in cwd.iterdir()}))
        return agent.RunResult(returncode=0, timed_out=False, out="Filled.", err="")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    spec = agent.AgentSpec("claude")
    agent_fill.run_agent_fill("https://example.com/apply", ADA, resume, letter, "", spec, work)
    [(cwd, prompt, files)] = runs
    assert cwd == uploads
    assert files == {resume.name: b"resume", letter.name: b"letter"}
    for name in files:
        assert str((uploads / name).resolve()) in prompt
        assert str((packet / name).resolve()) not in prompt


def test_run_agent_fill_keeps_the_shared_browser_heard_while_the_agent_runs(
    on_path, documents, monkeypatch, tmp_path
):
    seen = {}

    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None, idle=None):
        seen.update(prompt=prompt, idle=idle)
        return agent.RunResult(returncode=0, timed_out=False, out="Filled.", err="")

    def listen():
        pass

    monkeypatch.setattr(agent, "run_headless", fake_run)
    spec, url = agent.AgentSpec("claude"), "https://example.com/apply"
    agent_fill.run_agent_fill(
        url, ADA, RESUME, None, "", spec, tmp_path, endpoint="ws://127.0.0.1:9/x", idle=listen
    )
    assert seen["idle"] is listen
    assert "This browser blocks submitting a form" in seen["prompt"]


def test_run_agent_fill_handles_blocker(on_path, documents, monkeypatch, tmp_path):
    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        return agent.RunResult(
            returncode=0,
            timed_out=False,
            out="STOPPED: encountered a CAPTCHA challenge.",
            err="",
        )

    monkeypatch.setattr(agent, "run_headless", fake_run)
    res = agent_fill.run_agent_fill(
        "https://example.com/apply",
        ADA,
        RESUME,
        letter=None,
        answers="",
        spec=agent.AgentSpec("claude"),
        log_dir=tmp_path,
    )
    assert res.success is False
    assert res.stopped == "a CAPTCHA (a bot check for you to complete)"


@pytest.mark.parametrize(
    ("report", "resume"),
    [
        ("Filled all.\nRESUME STATUS: attached", "attached"),
        ("- **RESUME STATUS:** Attached.\nLeft: gender", "attached"),
        ("RESUME STATUS: \x1b[32mattached\x1b[0m", "attached"),
        ("RESUME STATUS: no field", "no field"),
        ("RESUME STATUS: not attached (the upload was refused)", "not attached"),
        ("RESUME STATUS: attached\nRESUME STATUS: not attached", "not attached"),
        ("RESUME STATUS: attached?? the page still says No file chosen", "unknown"),
        ("RESUME STATUS: attached failed", "unknown"),
        ("RESUME STATUS: attached\nRESUME STATUS: unsure", "unknown"),
        ("Filled everything and uploaded the resume.", "unknown"),
        ("", "unknown"),
    ],
)
def test_run_agent_fill_succeeds_only_when_the_agent_says_the_resume_is_attached(
    on_path, documents, monkeypatch, tmp_path, report, resume
):
    ran = agent.RunResult(returncode=0, timed_out=False, out=report, err="")
    monkeypatch.setattr(agent, "run_headless", lambda *a, **kw: ran)
    spec = agent.AgentSpec("claude")
    res = agent_fill.run_agent_fill("https://x.test/a", ADA, RESUME, None, "", spec, tmp_path)
    assert res.stopped is None
    assert res.resume == resume
    assert res.success is (resume in ("attached", "no field"))


def test_fill_prompt_asks_for_the_resume_status_line():
    prompt = agent_fill.fill_form_prompt("https://example.com/apply", ADA, RESUME)
    for status in ("attached", "not attached", "no field"):
        assert f'"RESUME STATUS: {status}' in prompt


# ---------------------------------------------------------------- the agent's report


@pytest.mark.parametrize(
    ("output", "lines"),
    [
        ("Filled:\n- Name\n\n\nLeft:\n- Gender\n", ["Filled:", "- Name", "", "Left:", "- Gender"]),
        ("\x1b[2J\x1b[1;31mred\x1b[0m", ["red"]),
        ("\x1b]0;a title\x07Filled", ["Filled"]),
        ("\x1b]8;;https://evil.test\x1b\\link\x1b]8;;\x1b\\", ["link"]),
        ("shown\rover\x08\x07\x00", ["shown", "over"]),
        ("a\x9b2Jb\x85c", ["a2Jb", "c"]),  # the one-character (C1) forms
        ("abc\u202edef\u200b\u2066", ["abcdef"]),  # text direction and invisible characters
        ("caf\u00e9\u00a0\u2192\tok", ["caf\u00e9 \u2192 ok"]),
        ("  \x1b[0m\n", []),
    ],
)
def test_report_lines_are_plain_text(output, lines):
    assert agent_fill.report_lines(output) == lines


def test_report_lines_wrap_so_no_line_runs_on_unmarked():
    lines = agent_fill.report_lines("- " + "word " * 60 + "x" * 200)
    assert len(lines) > 3
    assert max(map(len, lines)) <= agent_fill.REPORT_WIDTH


# ---------------------------------------------------------------- resuming after a blocker


def test_resumed_prompts_say_the_person_cleared_the_blocker_and_keep_the_rules():
    blocker = "a sign-in or account step"
    for prompt in (
        agent_fill.read_form_prompt("https://example.com/apply", resumed=blocker),
        agent_fill.fill_form_prompt("https://example.com/apply", ADA, RESUME, resumed=blocker),
    ):
        low = prompt.lower()
        assert "completed a sign-in or account step themselves" in low
        # still told to stop, not to get past it, if the page shows one again
        assert "stop" in low and "captcha" in low
    assert (
        "never submit"
        in agent_fill.fill_form_prompt(
            "https://example.com/apply", ADA, RESUME, resumed=blocker
        ).lower()
    )


def test_prompts_say_nothing_about_resuming_on_a_first_run():
    assert "themselves" not in agent_fill.read_form_prompt("https://example.com/apply")
    assert "themselves" not in agent_fill.fill_form_prompt("https://example.com/apply", ADA, RESUME)


@pytest.mark.parametrize("runner", ["read", "fill"])
def test_runners_pass_resumed_to_the_prompt(on_path, documents, monkeypatch, tmp_path, runner):
    prompts = []

    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        prompts.append(prompt)
        return agent.RunResult(returncode=0, timed_out=False, out="Done.", err="")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    spec = agent.AgentSpec("claude")
    if runner == "read":
        agent_fill.read_form("https://x.test/apply", spec, tmp_path, resumed="a CAPTCHA")
    else:
        agent_fill.run_agent_fill(
            "https://x.test/apply", ADA, RESUME, None, "", spec, tmp_path, resumed="a CAPTCHA"
        )
    assert "completed a CAPTCHA themselves" in prompts[0]


def test_wait_for_person_opens_the_form_and_resumes_on_enter():
    opened, asked, said = [], [], []

    def open_browser(url, until):
        opened.append(url)
        until(object())  # the person works in the browser while the terminal waits
        opened.append("closed")

    def ask(question):
        asked.append(question)
        return ""

    resume = agent_fill.wait_for_person(
        "https://x.test/apply", "a verification code", open_browser, ask=ask, say=said.append
    )
    assert resume is True
    assert opened == ["https://x.test/apply", "closed"]  # closed before the agent runs again
    assert "Enter" in asked[0]
    text = "\n".join(said)
    assert "a verification code" in text and "yourself" in text


@pytest.mark.parametrize("answer", ["q", "Q", " quit ", "stop", "n"])
def test_wait_for_person_stops_when_asked(answer):
    resume = agent_fill.wait_for_person(
        "https://x.test/apply",
        "a CAPTCHA",
        lambda url, until: until(None),
        ask=lambda q: answer,
        say=lambda s: None,
    )
    assert resume is False


def test_wait_for_person_stops_when_the_terminal_closes():
    def ask(question):
        raise EOFError

    resume = agent_fill.wait_for_person(
        "https://x.test/apply", "a CAPTCHA", lambda url, until: until(None), ask, say=lambda s: None
    )
    assert resume is False


# ---------------------------------------------------------------- the review's browser read


def test_the_browser_agent_is_off_until_the_server_turns_it_on():
    found = {"claude": "/bin/claude", "npx": "/bin/npx"}
    assert agent_fill.unavailable({}, found.get) == (f"{agent_fill.BROWSER_AGENT_VAR} isn't on")
    assert agent_fill.unavailable({agent_fill.BROWSER_AGENT_VAR: "off"}, found.get)
    assert agent_fill.unavailable({agent_fill.BROWSER_AGENT_VAR: " On "}, found.get) is None


def test_the_browser_agent_needs_claude():
    why = agent_fill.unavailable({agent_fill.BROWSER_AGENT_VAR: "on"}, {"npx": "/bin/npx"}.get)
    assert why == "'claude' isn't on PATH"


def test_the_browser_agent_needs_playwright_mcp_installed_or_npx_to_fetch_it():
    on = {agent_fill.BROWSER_AGENT_VAR: "on"}
    claude = {"claude": "/bin/claude"}
    assert agent_fill.unavailable(on, claude.get) == "neither 'playwright-mcp' nor 'npx' is on PATH"
    assert agent_fill.unavailable(on, (claude | {"npx": "/bin/npx"}).get) is None
    # the Docker image: the pinned install, and no npx
    image = claude | {"playwright-mcp": "/usr/local/bin/playwright-mcp"}
    assert agent_fill.unavailable(on, image.get) is None


def test_read_form_can_run_its_browser_headless(on_path, monkeypatch, tmp_path):
    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        return agent.RunResult(returncode=0, timed_out=False, out="[]", err="")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    agent_fill.read_form("https://example.com/apply", agent.AgentSpec("claude"), tmp_path)
    cfg = json.loads((tmp_path / "mcp_config.json").read_text(encoding="utf-8"))
    assert "--headless" not in cfg["mcpServers"]["playwright"]["args"]
    agent_fill.read_form(
        "https://example.com/apply", agent.AgentSpec("claude"), tmp_path, visible=False
    )
    cfg = json.loads((tmp_path / "mcp_config.json").read_text(encoding="utf-8"))
    assert "--headless" in cfg["mcpServers"]["playwright"]["args"]


def test_a_saved_form_read_loads_back(tmp_path):
    fields = [
        forms.Field("Resume", "file", True, "resume"),
        forms.Field("Why us?", "long", True, "q1", "In 200 words."),
    ]
    path = tmp_path / "forms" / "12.json"
    agent_fill.save_form(path, fields, url="https://example.com/apply", rule="No AI.")
    assert agent_fill.load_form(path) == fields
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert (saved["url"], saved["rule"]) == ("https://example.com/apply", "No AI.")
    assert saved["read"]  # when


def test_a_saved_read_is_used_for_a_day_and_only_for_its_own_form(tmp_path):
    path, url = tmp_path / "12.json", "https://example.com/apply"
    fields = [forms.Field("Resume", "file", True, "resume")]
    agent_fill.save_form(path, fields, url=url, rule="No AI.", text="Apply here.")
    saved = agent_fill.saved_read(path, url)
    assert (saved.fields, saved.text, saved.rule) == (fields, "Apply here.", "No AI.")
    day = timedelta(days=1)
    assert agent_fill.saved_read(path, url, now=saved.read + day) == saved
    assert agent_fill.saved_read(path, url, now=saved.read + day + timedelta(seconds=1)) is None
    assert agent_fill.saved_read(path, url, now=saved.read - timedelta(hours=1)) is None
    assert agent_fill.saved_read(path, "https://example.com/other") is None
    assert agent_fill.saved_read(tmp_path / "none.json", url) is None
    agent_fill.save_form(path, [], url=url)  # nothing read
    assert agent_fill.saved_read(path, url) is None
    path.write_text('{"fields": [{"label": "Resume"}], "url": "' + url + '"}', encoding="utf-8")
    assert agent_fill.saved_read(path, url) is None  # no date


def test_a_missing_or_broken_form_read_loads_as_none(tmp_path):
    assert agent_fill.load_form(tmp_path / "none.json") is None
    for text in ("{", "[]", '{"fields": "x"}', '{"fields": [{"kind": "long"}]}'):
        (tmp_path / "bad.json").write_text(text, encoding="utf-8")
        assert agent_fill.load_form(tmp_path / "bad.json") is None


# ---------------------------------------------------------------- a slow Playwright MCP


@pytest.mark.parametrize("asked, waits", [(None, "90000"), ("5000", "5000")])
@pytest.mark.parametrize("run", ["read", "fill"])
def test_a_browser_run_waits_for_a_slow_playwright_mcp(
    on_path, documents, monkeypatch, tmp_path, run, asked, waits
):
    """Claude Code starts without the browser tools once MCP_TIMEOUT (30 seconds unset) is up."""
    if asked:
        monkeypatch.setenv("MCP_TIMEOUT", asked)
    else:
        monkeypatch.delenv("MCP_TIMEOUT", raising=False)
    monkeypatch.setenv("JOB_PIPELINE_DB", "real.db")
    envs = []

    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        envs.append(env)
        return agent.RunResult(0, False, "[]", "")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    url, spec = "https://example.com/apply", agent.AgentSpec("claude")
    if run == "read":
        agent_fill.read_form(url, spec, tmp_path)
    else:
        agent_fill.run_agent_fill(url, ADA, RESUME, None, "", spec, tmp_path)
    [env] = envs
    assert env["MCP_TIMEOUT"] == waits
    assert "JOB_PIPELINE_DB" not in env  # still only what an agent may have


def test_a_fill_without_browser_tools_is_not_a_filled_form(
    on_path, documents, monkeypatch, tmp_path
):
    prompts = []

    def fake_run(argv, prompt, cwd, log_dir, timeout, env=None):
        prompts.append(prompt)
        return agent.RunResult(0, False, "STOPPED: no browser tools\nNothing was opened.", "")

    monkeypatch.setattr(agent, "run_headless", fake_run)
    spec = agent.AgentSpec("claude")
    res = agent_fill.run_agent_fill("https://x.test/a", ADA, RESUME, None, "", spec, tmp_path)
    assert '"STOPPED: no browser tools"' in prompts[0]
    assert res.stopped == agent_fill.NO_TOOLS and not res.success
