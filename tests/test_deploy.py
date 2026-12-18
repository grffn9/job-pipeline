"""The Docker deployment runs Apply's agent shell in Claude Code's OS sandbox (bubblewrap).

Docker's default seccomp profile refuses the user namespaces and mounts bubblewrap needs, so the
`app` service runs under the repo's own profile: Docker's default plus those syscalls.
"""

import json
from pathlib import Path

import pytest
import yaml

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


@pytest.mark.parametrize("name", STILL_REFUSED)
def test_the_rest_of_dockers_default_filter_stays(profile, name):
    assert not allowed(profile, name)


def test_the_profile_keeps_dockers_architectures_and_errno(profile):
    arches = {a["architecture"] for a in profile["archMap"]}
    assert {"SCMP_ARCH_X86_64", "SCMP_ARCH_AARCH64"} <= arches
    assert profile["defaultErrnoRet"] == 1  # EPERM, as Docker's default returns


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
