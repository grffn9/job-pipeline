"""The Docker deployment runs Apply's agent shell in Claude Code's OS sandbox (bubblewrap).

Docker's default seccomp profile refuses the user namespaces and mounts bubblewrap needs, so the
`app` service runs under the repo's own profile: Docker's default plus those syscalls.

The image also keeps the browser agent's pinned Playwright MCP and a Chromium it can start, so
the review can read forms in a browser on each account's own profile.
"""

import json
import re
from pathlib import Path

import pytest
import yaml

from job_pipeline import agent_fill

REPO = Path(__file__).resolve().parent.parent
# What bubblewrap calls to build the sandbox: a new user (and pid, net, mount) namespace, then
# its own root inside it.
BWRAP_SYSCALLS = ("clone", "unshare", "mount", "umount2", "pivot_root")
# Docker's default keeps these from a container without the matching capability, and the app
# has only Docker's default capabilities (DOCKER_CAPS).
STILL_REFUSED = ("kexec_load", "init_module", "finit_module", "delete_module", "bpf", "keyctl",
                 "add_key", "open_by_handle_at", "reboot", "swapon", "setns", "clone3",
                 "perf_event_open", "settimeofday", "syslog", "acct")  # fmt: skip
DOCKER_CAPS = frozenset({"CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_FSETID", "CAP_FOWNER", "CAP_MKNOD",
                         "CAP_NET_RAW", "CAP_SETGID", "CAP_SETUID", "CAP_SETFCAP", "CAP_SETPCAP",
                         "CAP_NET_BIND_SERVICE", "CAP_SYS_CHROOT", "CAP_KILL",
                         "CAP_AUDIT_WRITE"})  # fmt: skip


@pytest.fixture(scope="module")
def app():
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    return compose["services"]["app"]


@pytest.fixture(scope="module")
def profile(app):
    seccomp = [o for o in app.get("security_opt", []) if o.startswith("seccomp=")]
    assert len(seccomp) == 1, "the app service names one seccomp profile"
    path = REPO / seccomp[0].removeprefix("seccomp=")
    assert path.is_file(), f"{path} is missing"
    return json.loads(path.read_text(encoding="utf-8"))


def allowed(profile: dict, name: str, caps: frozenset = DOCKER_CAPS, arch: str = "amd64") -> bool:
    """Whether `name` is allowed with any arguments, for a container with `caps` on `arch`,
    reading the rules the way Docker does (includes/excludes decide which rules load)."""
    for rule in profile["syscalls"]:
        if name not in rule["names"] or rule["action"] != "SCMP_ACT_ALLOW" or rule.get("args"):
            continue
        inc, exc = rule.get("includes") or {}, rule.get("excludes") or {}
        if not set(inc.get("caps", ())) <= caps or caps & set(exc.get("caps", ())):
            continue
        if ("arches" in inc and arch not in inc["arches"]) or arch in exc.get("arches", ()):
            continue
        return True
    return False


def test_the_app_keeps_dockers_default_capabilities(app):
    assert "cap_add" not in app and "privileged" not in app


def test_compose_runs_the_agent_sandbox_by_default(app):
    assert app["environment"]["JOB_PIPELINE_AGENT_SANDBOX"] == "${JOB_PIPELINE_AGENT_SANDBOX:-on}"


def test_the_app_is_not_simply_unconfined(app, profile):
    assert not any("unconfined" in o for o in app.get("security_opt", []))
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"  # an allowlist, like Docker's


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("name", BWRAP_SYSCALLS)
def test_bubblewrap_can_build_its_sandbox_without_cap_sys_admin(profile, name, arch):
    assert allowed(profile, name, arch=arch)


def test_chromium_can_build_its_sandbox_with_every_capability_dropped(app, profile):
    # its renderers' helper process moves into an empty root; Docker's default asks CAP_SYS_CHROOT
    assert app["cap_drop"] == ["ALL"]
    assert allowed(profile, "chroot", caps=frozenset())


@pytest.mark.parametrize("name", STILL_REFUSED)
def test_the_rest_of_dockers_default_filter_stays(profile, name):
    assert not allowed(profile, name)


def test_the_profile_keeps_dockers_architectures_and_errno(profile):
    arches = {a["architecture"] for a in profile["archMap"]}
    assert {"SCMP_ARCH_X86_64", "SCMP_ARCH_AARCH64"} <= arches
    assert profile["defaultErrnoRet"] == 1  # EPERM, as Docker's default returns


def _security(app: dict, systempaths: str) -> list[str]:
    """The app's security_opt as compose fills it in with JOB_PIPELINE_SYSTEMPATHS set to this."""

    def fill(found: re.Match) -> str:
        kind, word = found.groups()
        return (word if systempaths else "") if kind == "+" else (systempaths or word)

    return [re.sub(r"\$\{JOB_PIPELINE_SYSTEMPATHS:([+-])([^}]*)\}", fill, o)
            for o in app["security_opt"]]  # fmt: skip


def test_docker_keeps_its_own_apparmor_profile_and_masks_by_default(app):
    assert _security(app, "")[2:] == ["apparmor=", "no-new-privileges"]


def test_the_masks_only_come_off_under_the_repos_apparmor_profile(app):
    assert _security(app, "unconfined")[2:] == ["apparmor=job-pipeline", "systempaths=unconfined"]


def test_the_apparmor_profile_allows_no_mount_outside_bubblewraps_paths():
    lines = (REPO / "deploy" / "apparmor-job-pipeline").read_text(encoding="utf-8").splitlines()
    assert "profile job-pipeline flags=(attach_disconnected,mediate_deleted) {" in lines
    mounts = [line.strip() for line in lines if line.strip().startswith("mount")]
    assert mounts and "mount," not in mounts
    places = ("/", "/tmp/", "/tmp/newroot/", "/proc/", "/oldroot/")
    for rule in mounts:
        target = rule.rstrip(",").rpartition(" -> ")[2]
        assert target in places or target.startswith("/newroot/"), rule


def _apparmor_regex(glob: str) -> re.Pattern:
    """An AppArmor path glob as a regex: `*` and `?` stop at a slash, `**` doesn't, `{a,b}` is
    either one. Its `[...]` classes are written as a regex's."""
    as_regex = {"**": ".*", "*": "[^/]*", "?": "[^/]", "{": "(?:", ",": "|", "}": ")"}
    parts = re.findall(r"\[[^]]*\]|\*\*|.", glob)
    return re.compile("".join(p if len(p) > 2 else as_regex.get(p, re.escape(p)) for p in parts))


def _read_denied(path: str) -> bool:
    """Whether the AppArmor profile denies reading this path (a folder's ends with a slash)."""
    text = (REPO / "deploy" / "apparmor-job-pipeline").read_text(encoding="utf-8")
    rules = re.findall(r"^  deny (/\S+) (\w+),$", text, re.MULTILINE)
    return any("r" in modes and _apparmor_regex(glob).fullmatch(path) for glob, modes in rules)


@pytest.mark.parametrize("root", ["/", "/newroot/", "/oldroot/"])
@pytest.mark.parametrize("cpu", ["cpu0", "cpu7", "cpu12", "cpu255"])
def test_the_apparmor_profile_denies_cpu_thermal_throttle(root, cpu):
    folder = f"{root}sys/devices/system/cpu/{cpu}/thermal_throttle/"
    assert _read_denied(folder)
    assert _read_denied(folder + "core_throttle_count")


@pytest.mark.parametrize(
    "path",
    [
        "",
        "online",
        "cpu0/",
        "cpu0/topology/core_id",
        "cpufreq/",
        "cpufreq/policy0/scaling_cur_freq",
    ],
)
def test_the_apparmor_profile_leaves_the_rest_of_the_cpu_folder_readable(path):
    assert not _read_denied(f"/sys/devices/system/cpu/{path}")


DOCKERFILE = (REPO / "Dockerfile").read_text(encoding="utf-8")


def test_dockerfile_installs_node_and_locked_npm_ci():
    assert "node" in DOCKERFILE and "COPY package.json package-lock.json" in DOCKERFILE
    assert "npm ci" in DOCKERFILE
    lock = json.loads((REPO / "package-lock.json").read_text(encoding="utf-8"))
    assert "node_modules/model-backends" in lock["packages"]


def test_model_backends_comes_from_dev_folder_or_github_without_credentials():
    assert "dev/model-backends" in DOCKERFILE
    assert "https://github.com/" in DOCKERFILE and "ssh://git@github.com/" in DOCKERFILE
    assert "GITHUB_TOKEN" not in DOCKERFILE and "NPM_TOKEN" not in DOCKERFILE
    assert "dev" not in (REPO / ".dockerignore").read_text().split()


def test_image_keeps_soffice_and_runs_a_startup_self_check():
    assert "libreoffice" in DOCKERFILE
    assert 'ENTRYPOINT ["selfcheck"]' in DOCKERFILE
    script = (REPO / "deploy" / "selfcheck.sh").read_text(encoding="utf-8")
    for needed in ("Node is missing", "model-backends package is missing", "soffice"):
        assert needed in script
    assert 'exec "$@"' in script


def test_compose_persists_users_db_and_profiles(app):
    assert "app-data:/data" in app["volumes"]
    assert app["environment"]["JOB_PIPELINE_PROFILES"] == "/data/profiles"
    assert "app-data" in yaml.safe_load((REPO / "docker-compose.yml").read_text())["volumes"]


def test_compose_gives_the_app_its_ai_profile_settings_off_by_default(app):
    for name in ("AI_PROFILE_URL", "AI_PROFILE_TOKEN", "AI_PROFILE_PAGE"):
        assert app["environment"][name] == f"${{{name}:-}}"


def test_deploy_doc_describes_the_build():
    doc = (REPO / "docs" / "DEPLOY.md").read_text(encoding="utf-8")
    for needed in ("npm ci", "dev/model-backends", "self-check", "soffice"):
        assert needed in doc


def test_scanning_doc_matches_the_bundled_openrouter_budget():
    models_file = REPO / "src" / "job_pipeline" / "ai_models.yaml"
    settings = yaml.safe_load(models_file.read_text(encoding="utf-8"))
    limits = settings["accounts"]["openrouter"]["limits"]
    monthly = next(limit["usd"] for limit in limits if limit["window"] == "month")
    doc = (REPO / "docs" / "SCANNING.md").read_text(encoding="utf-8")
    assert f"OpenRouter at ${monthly} per rolling 30 days" in doc


def test_deploy_doc_explains_the_anthropic_gateway_boundary():
    doc = " ".join((REPO / "docs" / "DEPLOY.md").read_text(encoding="utf-8").split())
    assert (
        "reach your own Apply agent but never one that builds packets on an account's own AI" in doc
    )
    assert "server's `ANTHROPIC_BASE_URL` applies only to server-owned credentials" in doc
    assert "neither the account's key nor its AI requests are sent to the server's gateway" in doc


# ---------------------------------------------------------------- the review's browser reads


@pytest.fixture(scope="module")
def dockerfile():
    return (REPO / "Dockerfile").read_text(encoding="utf-8")


def _arg(dockerfile: str, name: str) -> str:
    [value] = re.findall(rf"^ARG {name}=(\S+)$", dockerfile, re.MULTILINE)
    return value


def test_the_image_installs_the_pinned_playwright_mcp(dockerfile):
    # the release agent_fill runs, so the image and a local npx run the same one
    assert _arg(dockerfile, "PLAYWRIGHT_MCP_VERSION") == agent_fill.PLAYWRIGHT_MCP_VERSION
    assert 'npm install -g "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}"' in dockerfile


def test_the_image_keeps_a_chromium_appuser_can_start(dockerfile):
    root, appuser = dockerfile.split("\nUSER appuser\n")
    # its system libraries, installed as root by the pinned release's own playwright-core
    assert "playwright-core/cli.js" in root and "install-deps chromium" in root
    # the browser itself in appuser's own cache, started once so a missing library fails the build
    assert "playwright-mcp install-browser --no-shell chromium" in appuser
    assert "--dump-dom about:blank" in appuser
    # and the agent asks for that browser
    assert re.search(r"^\s+JOB_PIPELINE_BROWSER=chromium\b", appuser, re.MULTILINE)


def test_the_image_never_downloads_playwright_mcp_at_run_time():
    installed = {
        "claude": "/usr/local/bin/claude",
        "playwright-mcp": "/usr/local/bin/playwright-mcp",
    }
    server = agent_fill.mcp_config("chromium", environ={}, which=installed.get)
    assert server["mcpServers"]["playwright"]["command"] == "playwright-mcp"
    assert "npx" not in json.dumps(server)
    # and with no npx in the image, the server still offers the reads
    assert agent_fill.unavailable({agent_fill.BROWSER_AGENT_VAR: "on"}, installed.get) is None


def test_compose_turns_the_browser_reads_on_with_chromiums_sandbox(app):
    env = app["environment"]
    assert env[agent_fill.BROWSER_AGENT_VAR] == "${JOB_PIPELINE_BROWSER_AGENT:-on}"
    assert env[agent_fill.BROWSER_SANDBOX_VAR] == "${JOB_PIPELINE_BROWSER_SANDBOX:-on}"


def test_no_browser_profile_is_shared_between_accounts(app, dockerfile):
    # each account's runs get their own (accounts.AccountPaths.environ); one set for the whole
    # server would put every account's reads on the same cookies and sign-ins
    assert "JOB_PIPELINE_BROWSER_PROFILE" not in app["environment"]
    assert "JOB_PIPELINE_BROWSER_PROFILE" not in dockerfile


def test_the_image_installs_a_pinned_codex_for_accounts_on_openai(dockerfile):
    assert re.fullmatch(r"\d+\.\d+\.\d+", _arg(dockerfile, "CODEX_CLI_VERSION"))
    assert '"@openai/codex@${CODEX_CLI_VERSION}"' in dockerfile


def test_the_image_installs_a_pinned_gemini_cli_for_accounts_on_gemini(dockerfile):
    assert re.fullmatch(r"\d+\.\d+\.\d+", _arg(dockerfile, "GEMINI_CLI_VERSION"))
    assert '"@google/gemini-cli@${GEMINI_CLI_VERSION}"' in dockerfile
