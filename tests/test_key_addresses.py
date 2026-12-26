"""An account's own keys reach only their own provider, whatever address and headers the server's
environment gives its own Claude calls.

Every provider here is a small server on this computer that notes the key it was sent, and every
key is made up. A proxy on this computer takes, and refuses, anything meant for elsewhere.
"""

from __future__ import annotations

import http.server
import json
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_byo_ai_routing import HOST_ANTHROPIC, HOST_OPENROUTER, KEY_A, KEY_OPENROUTER, SECRET

from job_pipeline import accounts, ai_adapters, llm, model_backends
from job_pipeline.router import Router

GATEWAY_TOKEN = "made-up-gateway-token"
OWN = {"anthropic": KEY_A, "openrouter": KEY_OPENROUTER}
TASKS = {"classify": False, "find_board": True}  # one without web search, one with it


@pytest.fixture
def servers(monkeypatch):
    """Anthropic, OpenRouter, a gateway of the server's and the proxy. `got` is each request as
    (server, key, its x-gateway header), or ("elsewhere", the host asked for, None)."""
    got: list[tuple] = []
    urls, running = {}, []

    def start(name):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_CONNECT(self):
                got.append(("elsewhere", self.path, None))
                self.send_error(403)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                key = self.headers.get("x-api-key") or self.headers.get("Authorization") or ""
                got.append((name, key.removeprefix("Bearer "), self.headers.get("x-gateway")))
                # A limit: the router then asks the account's next provider too.
                body = json.dumps({"type": "error", "error": {
                    "type": "rate_limit_error", "message": "busy"}}).encode()  # fmt: skip
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("x-should-retry", "false")
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        running.append(server)
        urls[name] = f"http://127.0.0.1:{server.server_address[1]}"

    for name in ("anthropic", "openrouter", "gateway", "elsewhere"):
        start(name)
    for var in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(var, urls["elsewhere"])
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(var, "127.0.0.1")
    monkeypatch.setenv("NODE_USE_ENV_PROXY", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", HOST_ANTHROPIC)
    monkeypatch.setenv("OPENROUTER_API_KEY", HOST_OPENROUTER)
    for name in ("anthropic", "openai"):  # conftest's no_real_ai refuses them
        monkeypatch.setitem(ai_adapters.ADAPTERS, name, getattr(ai_adapters, f"run_{name}"))
    yield SimpleNamespace(got=got, urls=urls)
    for server in running:
        server.shutdown()
        server.server_close()


@pytest.fixture(params=["bridge", "direct"])
def way(request, monkeypatch):
    """Each way a call is made: through model-backends, or from this process."""
    if request.param == "bridge":
        request.getfixturevalue("model_backends_on")
    else:
        pytest.importorskip("anthropic")
        monkeypatch.setenv(model_backends.SWITCH_VAR, "off")
    return request.param


@pytest.fixture
def account(tmp_path, monkeypatch):
    """Makes an account that saved the keys of `saved` and, given one, switched to `preferred`."""
    monkeypatch.setattr(accounts, "check_key", lambda *a, **kw: True)

    def make(saved, preferred=None) -> accounts.Credential:
        cred = accounts.Credential(tmp_path / "acct", SECRET)
        for name in saved:
            cred.save(OWN[name], name)
        if preferred:
            cred.set_preferred(preferred)
        return cred

    return make


def use_gateway(monkeypatch, servers, headers="") -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", servers.urls["gateway"])
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", f"x-gateway: {GATEWAY_TOKEN}{headers}")


def asked(router: Router, task: str, servers) -> set[tuple]:
    """What the servers got when router, with only its API models, was given task."""
    there = f"{servers.urls['openrouter']}/api/v1"
    router.backends = [
        replace(b, base_url=there) if b.account == "openrouter" else b
        for b in router.backends
        if b.adapter in ("anthropic", "openai")
    ]
    router.deciders = []
    servers.got.clear()
    with pytest.raises(llm.LLMError):
        router.run("p", web=TASKS[task], task=task)
    return set(servers.got)


@pytest.mark.parametrize("where", ["in the page's process", "in a run"])
@pytest.mark.parametrize(
    "saved, preferred",
    [
        (["anthropic"], None),
        (["openrouter"], None),
        (["anthropic", "openrouter"], "anthropic"),
        (["anthropic", "openrouter"], "openrouter"),
    ],
)
def test_an_accounts_keys_reach_only_their_own_provider(
    way, servers, account, monkeypatch, tmp_path, saved, preferred, where
):
    # what the server's own headers sign in with would take the place of the account's key
    use_gateway(monkeypatch, servers, f"\nAuthorization: Bearer {GATEWAY_TOKEN}")
    monkeypatch.setattr(ai_adapters, "ANTHROPIC_URL", servers.urls["anthropic"], raising=False)
    cred = account(saved, preferred)
    expected = {(name, OWN[name], None) for name in saved}
    if where == "in a run":
        for name, value in cred.environ().items():
            monkeypatch.setenv(name, value)
        if preferred == "openrouter":  # its agent's sign-in blanks the Anthropic key there
            expected = {("openrouter", KEY_OPENROUTER, None)}
    for task in TASKS:
        ledger = tmp_path / f"{task}.jsonl"  # its own: a limit pauses the provider in it
        if where == "in a run":
            router = Router.load(ledger=ledger)
        else:
            router = llm.user_backend(tmp_path / "acct", ledger=ledger, credential=cred)
        assert asked(router, task, servers) == expected, task


def test_an_accounts_anthropic_key_goes_to_anthropics_own_address(
    way, servers, account, monkeypatch, tmp_path
):
    for var in ("ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS"):
        monkeypatch.delenv(var, raising=False)
    cred = account(["anthropic"])
    for gateway in (False, True):
        if gateway:
            use_gateway(monkeypatch, servers)
        for task in TASKS:
            ledger = tmp_path / f"{task}-{gateway}.jsonl"
            router = llm.user_backend(tmp_path / "acct", ledger=ledger, credential=cred)
            assert asked(router, task, servers) == {("elsewhere", "api.anthropic.com:443", None)}


def test_the_servers_own_key_still_goes_to_its_gateway(way, servers, monkeypatch, tmp_path):
    use_gateway(monkeypatch, servers)
    for task in TASKS:
        router = Router.load(ledger=tmp_path / f"{task}.jsonl")
        assert asked(router, task, servers) == {
            ("gateway", HOST_ANTHROPIC, GATEWAY_TOKEN),
            ("openrouter", HOST_OPENROUTER, None),
        }
