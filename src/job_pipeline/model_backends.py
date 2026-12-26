"""Python bridge to the Node.js `model-backends` package.

All secrets and prompts are passed over stdin JSON (never argv). `model-backends` keeps no usage
ledger here: spend and pauses are the router's (ai_usage.py).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from . import redact, service_tokens

BRIDGE = Path(__file__).with_name("model_backends_bridge.mjs")
REPO_NODE_MODULES = Path(__file__).resolve().parents[2] / "node_modules"


class ModelBackendsError(RuntimeError):
    """An error returned by `model-backends` (ConnectError or BackendError). used is what the
    failed call used, as a reply's own fields (inputTokens, outputTokens, ...), when known."""

    def __init__(
        self,
        kind: str,
        message: str,
        retry_after: float | None = None,
        used: dict | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after
        self.used = used or {}


LOCAL_VAR = "MODEL_BACKENDS_DIR"  # a model-backends checkout to use instead of the installed one
SWITCH_VAR = "JOB_PIPELINE_MODEL_BACKENDS"  # "off": call each provider directly instead
BUILTIN_SEARCH = "builtin"  # a backend's webTool when its model searches the web by itself
OFF = ("off", "0", "false", "no")
ENTRY_VAR = "MODEL_BACKENDS_ENTRY"  # what the bridge imports: a file URL, else the npm package


def _built(folder: Path) -> Path | None:
    """The built entry of a model-backends folder (its dist/index.js), or None."""
    entry = folder / "dist" / "index.js"
    return entry if entry.is_file() else None


def _dev_folders() -> list[Path]:
    """The `dev` folders code lives in: ~/dev, and C:\\dev on Windows."""
    found = [Path.home() / "dev"]
    if os.name == "nt":
        found.append(Path(Path.home().anchor) / "dev")
    return found


def _local_checkouts() -> list[Path]:
    """Where a local model-backends checkout may be: MODEL_BACKENDS_DIR, else a `dev` folder."""
    found = []
    if given := (os.environ.get(LOCAL_VAR) or "").strip():
        found.append(Path(given).expanduser())
    return found + [folder / "model-backends" for folder in _dev_folders()]


def entry() -> str | None:
    """What the bridge imports model-backends from: a built local checkout in the `dev` folder
    when present (with its own node_modules), else the copy package.json installs from GitHub
    (`npm ci`), else one on NODE_PATH. A file URL, "model-backends" for the installed package,
    or None when there is none."""
    for folder in _local_checkouts():
        built = _built(folder)
        if built is not None and (folder / "node_modules").is_dir():
            return built.resolve().as_uri()
    if (REPO_NODE_MODULES / "model-backends" / "package.json").is_file():
        return "model-backends"  # node finds it from the bridge, up the folders
    for folder in (os.environ.get("NODE_PATH") or "").split(os.pathsep):
        built = _built(Path(folder) / "model-backends") if folder else None
        if built is not None:
            return built.resolve().as_uri()
    return None


def available() -> bool:
    """Whether AI calls and connections go through `model-backends`: Node.js and the package
    are here, and JOB_PIPELINE_MODEL_BACKENDS doesn't turn it off."""
    if (os.environ.get(SWITCH_VAR) or "").strip().lower() in OFF:
        return False
    return bool(shutil.which("node") and BRIDGE.is_file() and entry() is not None)


def user_for(
    keys: Mapping[str, str],
    logins: Mapping[str, Mapping[str, str]] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict:
    """The `forUser` UserAi for one account's own AI: its keys ({env var: key}) and the plans it
    signed in to (accounts.Credential.logins: {"claude": {CLAUDE_CONFIG_DIR}, "copilot":
    {COPILOT_GITHUB_TOKEN}}). A login named without its variables (llm.own_logins, in a run
    whose environment already holds them) takes them from environ."""
    env = os.environ if environ is None else environ
    logins = logins or {}
    user: dict = {"keys": {k: v.strip() for k, v in keys.items() if v and v.strip()}}
    for cli, var, field in (
        ("claude", "CLAUDE_CONFIG_DIR", "claudeConfigDir"),
        ("copilot", "COPILOT_GITHUB_TOKEN", "copilotToken"),
    ):
        if cli in logins:
            value = (logins[cli].get(var) or env.get(var) or "").strip()
            if value:
                user[field] = value
    return user


def _keys(payload: Mapping, environ: Mapping[str, str]) -> list[str | None]:
    """Every key and token a request to the bridge carries, or its environment holds."""
    user = payload.get("user") or {}
    backends = (payload.get("connections") or {}).get("backends") or []
    return [
        *(payload.get(name) for name in ("key", "openrouterKey", "copilotToken")),
        *(user.get("keys") or {}).values(),
        user.get("copilotToken"),
        *(b.get("apiKey") for b in backends),
        *(key for b in backends for key in redact.env_keys(b.get("login") or {})),
        *redact.env_keys(payload.get("cliEnv") or {}),
        *redact.env_keys(environ),
    ]


def call(
    action: str,
    *,
    timeout: float = 60.0,
    env: Mapping[str, str] | None = None,
    **payload,
) -> dict:
    """Invoke one action on `model_backends_bridge.mjs` and return its parsed JSON response. An
    error never names a key the request carried, whichever model-backends answered."""
    node = shutil.which("node")
    if not node:
        raise ModelBackendsError("unavailable", "Node.js is not installed")
    found = entry()
    if found is None:
        raise ModelBackendsError("unavailable", "model-backends is not installed")
    given = os.environ if env is None else env
    run_env = service_tokens.without(given)
    run_env[ENTRY_VAR] = found
    body = json.dumps({"action": action, **payload})
    try:
        done = subprocess.run(
            [node, str(BRIDGE)],
            input=body,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            env=run_env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ModelBackendsError("timeout", f"model-backends {action} timed out") from None
    except OSError as e:
        raise ModelBackendsError("unavailable", f"could not run model-backends: {e}") from None
    if done.returncode != 0 and not done.stdout.strip():
        said = redact.keys((done.stderr or "").strip(), _keys(payload, given))
        detail = said[:300] or f"exit {done.returncode}"
        raise ModelBackendsError("unavailable", f"model-backends {action} failed: {detail}")
    try:
        data = json.loads(done.stdout)
    except ValueError:
        raise ModelBackendsError(
            "unavailable", f"model-backends {action} returned invalid JSON"
        ) from None
    if not isinstance(data, dict):
        raise ModelBackendsError("unavailable", f"model-backends {action} returned invalid reply")
    if not data.get("ok"):
        retry_ms = data.get("retryAfterMs")
        retry_s = float(retry_ms) / 1000.0 if isinstance(retry_ms, int | float) else None
        said = str(data.get("error") or f"model-backends {action} failed")
        raise ModelBackendsError(
            str(data.get("kind") or "unavailable"),
            redact.keys(said, _keys(payload, given)),
            retry_after=retry_s,
            used=data.get("used"),
        )
    return data


def catalog() -> list[dict]:
    """Return `model-backends`'s PROVIDER_CATALOG entries."""
    return list(call("catalog")["providers"])


def validate_key(provider_id: str, key: str) -> str:
    """Validate key format via `model-backends` `validateKey`; returns the trimmed key."""
    return str(call("validate_key", provider=provider_id, key=key)["key"])


def check_key(provider_id: str, key: str, timeout: float = 10.0) -> bool:
    """Check key via `model-backends` `checkKey` (True=accepted, False=unchecked)."""
    res = call("check_key", timeout=timeout + 5.0, provider=provider_id, key=key,
               timeoutMs=int(timeout * 1000))  # fmt: skip
    return res.get("status") == "accepted"


def start_oauth(callback_url: str, owner: str = "") -> tuple[str, dict]:
    """Start an OpenRouter OAuth PKCE flow via `model-backends`."""
    res = call("start_oauth", callbackUrl=callback_url, owner=owner)
    return str(res["url"]), dict(res["pending"])


def finish_oauth(code: str, state: str, pending: dict, owner: str = "") -> tuple[str, bool]:
    """Finish an OpenRouter OAuth PKCE flow via `model-backends`."""
    res = call("finish_oauth", code=code, state=state, pending=pending, owner=owner)
    return str(res["key"]), res.get("status") == "accepted"


def start_device(client_id: str, client_secret: str = "") -> dict:
    """Start GitHub device sign-in via `model-backends`."""
    app = {"clientId": client_id, **({"clientSecret": client_secret} if client_secret else {})}
    return dict(call("start_device", app=app)["signIn"])


def poll_device(client_id: str, sign: dict, client_secret: str = "") -> dict:
    """Poll GitHub device sign-in via `model-backends`."""
    app = {"clientId": client_id, **({"clientSecret": client_secret} if client_secret else {})}
    return call("poll_device", app=app, sign=sign)


def refresh_github(token: dict, client_id: str, client_secret: str) -> dict:
    """Refresh an expiring GitHub Copilot token via `model-backends`."""
    app = {"clientId": client_id, "clientSecret": client_secret}
    return dict(call("refresh_github", app=app, token=token)["token"])


def user_env(
    *, claude_config_dir: str = "", copilot_token: str = "", openrouter_key: str = ""
) -> dict[str, dict[str, str]]:
    """Build per-user CLI environment variables via `model-backends` (`forUser` helpers)."""
    res = call(
        "user_env",
        claudeConfigDir=claude_config_dir,
        copilotToken=copilot_token,
        openrouterKey=openrouter_key,
    )
    return {k: dict(res[k]) for k in ("claude", "copilot", "openrouterClaude") if k in res}


def for_user(connections: dict, user: dict) -> dict:
    """Bind connections to one user's own keys/logins via `model-backends` `forUser`."""
    return call("for_user", connections=connections, user=user)


def backend_to_mb(spec, *, web: bool = False) -> dict:
    """Convert a `router.BackendSpec` into a `model-backends` Backend object."""
    adapter = spec.adapter
    command = None
    if adapter == "cli":
        if spec.cli == "claude":
            adapter = "claude-cli"
            command = "claude"
        elif spec.cli == "copilot":
            adapter = "copilot"
            command = "copilot"
        elif spec.cli == "gemini":
            adapter = "agy"
            command = "agy"
    extra_body = dict(spec.extra_body) if getattr(spec, "extra_body", None) else {}
    if (
        web
        and adapter == "openai"
        and getattr(spec, "web", False)
        and getattr(spec, "web_tool", "") != BUILTIN_SEARCH
    ):
        extra_body = {**extra_body, "plugins": [{"id": "web"}]}
    out: dict = {
        "id": spec.id,
        "label": spec.label or spec.id,
        "account": spec.account or spec.id,
        "adapter": adapter,
        "model": spec.model or "",
        "efforts": [spec.effort] if getattr(spec, "effort", "") else [],
        "price": {
            "input": float(getattr(spec, "price_input", 0) or 0),
            "output": float(getattr(spec, "price_output", 0) or 0),
        },
        "env": {},
    }
    if command:
        out["command"] = command
    if getattr(spec, "base_url", ""):
        out["baseUrl"] = spec.base_url.rstrip("/")
    if getattr(spec, "api_key_env", ""):
        out["apiKeyEnv"] = spec.api_key_env
    if extra_body:
        out["extraBody"] = extra_body
    if getattr(spec, "key", ""):
        out["apiKey"] = spec.key
    if getattr(spec, "login", None):
        out["login"] = dict(spec.login)
    return out


def run(
    backends: list[dict],
    accounts: list[dict],
    prompt: str,
    *,
    task: str = "chat",
    effort: str = "",
    max_output_tokens: int = 0,
    user: dict | None = None,
    timeout: float = 600.0,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Execute a prompt through `model-backends` `runWithFallback`."""
    return call(
        "run",
        timeout=timeout + 10.0,
        env=env,
        connections={"accounts": accounts, "backends": backends},
        user=user,
        task=task,
        prompt=prompt,
        effort=effort or None,
        maxOutputTokens=max_output_tokens or None,
        timeoutMs=int(timeout * 1000),
    )


def web_run(
    provider: str,
    *,
    key: str,
    model: str,
    prompt: str,
    effort: str = "",
    max_tokens: int = 0,
    searches: int = 0,
    web_tool: str = "",
    url: str = "",
    base_url: str = "",
    key_name: str = "",
    what: str = "",
    timeout: float = 600.0,
    env: Mapping[str, str] | None = None,
) -> dict:
    """One call with the provider's own web search ("anthropic": the Messages API's search tool;
    "gemini": Google Search grounding), which `model-backends`' tool-free adapters don't offer,
    made by the bridge with the account's own key."""
    return call(
        "web_run",
        timeout=timeout + 15.0,
        env=env,
        provider=provider,
        key=key,
        model=model,
        prompt=prompt,
        effort=effort,
        maxTokens=max_tokens,
        searches=searches,
        webTool=web_tool,
        url=url,
        baseUrl=base_url,
        keyName=key_name,
        what=what,
        timeoutMs=int(timeout * 1000),
    )


def cli_exec(
    command: str | list[str],
    prompt: str,
    *,
    env: Mapping[str, str],
    cwd: str | Path | None = None,
    timeout: float = 600.0,
) -> tuple[int, str, str]:
    """Run a CLI the caller built the command for (llm.launch_command), with the prompt on
    stdin, through the bridge: (exit code, stdout, stderr). Raises TimeoutError when it ran
    past `timeout`. `env` is the CLI's whole environment, secrets and sign-ins included, and goes
    to the bridge over stdin like the prompt."""
    verbatim = isinstance(command, str)
    if isinstance(command, str):  # cmd.exe /d /s /c "..." (a Windows .cmd shim), taken as written
        head, _, line = command.partition(" /c ")
        argv = [*head.split(), "/c", line]
    else:
        argv = list(command)
    res = call(
        "cli_exec",
        timeout=timeout + 15.0,
        argv=argv,
        verbatim=verbatim,
        cliEnv=dict(env),
        input=prompt,
        cwd=str(cwd) if cwd else None,
        timeoutMs=int(timeout * 1000),
    )
    if res.get("timedOut"):
        raise TimeoutError(f"{argv[0]} ran past {timeout:g}s")
    return int(res["code"]), str(res.get("stdout") or ""), str(res.get("stderr") or "")
