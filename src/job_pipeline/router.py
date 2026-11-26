"""Route each AI task to the best model that can run here, the way model-switchboard does.

ai_models.yaml lists the backends (CLIs and APIs) with 0-10 skills per task. For a task the
router drops the backends that can't take it (CLI missing, key unset, no web search when the
task needs it, not sandboxed for pasted text), scores the rest on skill, price and bias, and
runs them best first: a failure moves the task to the next. `--llm auto` and the ui use it;
an explicit `--llm copilot,claude` still runs llm.Chain.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import ai_adapters
from .ai_adapters import LimitError, MissingError
from .llm import Chain, LLMError, _find_gemini, extract_json

AUTO = "auto"
CONFIG = Path(__file__).with_name("ai_models.yaml")
ENV_VAR = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


@dataclass(frozen=True)
class Task:
    name: str
    web: bool = False
    untrusted: bool = False
    cost_weight: float = 1.0


@dataclass(frozen=True)
class BackendSpec:
    id: str
    adapter: str
    account: str = ""
    label: str = ""
    model: str = ""
    cli: str = ""
    api_key_env: str = ""
    base_url: str = ""
    web: bool = False
    web_tool: str = ""
    sandboxed: bool = False
    effort: str = ""
    max_tokens: int = 0
    price_output: float = 0.0
    bias: float = 0.0
    skills: dict[str, float] = field(default_factory=dict)

    def missing(self) -> str:
        """Why this backend can't run here, or "" when it can."""
        if self.adapter == "cli":
            if self.cli == "gemini":
                return "" if _find_gemini() else "no agy or gemini CLI installed"
            return "" if shutil.which(self.cli) else f"the {self.cli} CLI isn't installed"
        if not os.environ.get(self.api_key_env, "").strip():
            return f"{self.api_key_env} isn't set"
        return ""

    def score(self, task: Task) -> float:
        cost = math.log10(1 + max(self.price_output, 0.0))
        return self.skills[task.name] + self.bias - task.cost_weight * cost


def _expand(value):
    """${VAR} and ${VAR:-default} in a config string, from the environment."""
    if isinstance(value, str):
        return ENV_VAR.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def _number(value, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise LLMError(f"{where} must be a number, not {value!r}")
    return float(value)


def load_config(path: Path | None = None) -> tuple[dict[str, Task], list[BackendSpec], int]:
    """The tasks, backends (in config order) and fallback limit from ai_models.yaml, checked."""
    path = path or Path(os.environ.get("JOB_PIPELINE_AI_MODELS") or CONFIG)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as e:
        raise LLMError(f"can't read the AI model list {path}: {e}") from None
    if not isinstance(raw, dict):
        raise LLMError(f"{path.name} must be a mapping")
    tasks: dict[str, Task] = {}
    for name, t in (raw.get("tasks") or {}).items():
        t = t or {}
        tasks[name] = Task(
            name,
            web=bool(t.get("web")),
            untrusted=bool(t.get("untrusted")),
            cost_weight=_number(t.get("costWeight", 1.0), f"tasks.{name}.costWeight"),
        )
    backends: list[BackendSpec] = []
    seen: set[str] = set()
    for b in raw.get("backends") or []:
        b = _expand(b or {})
        bid = str(b.get("id") or "")
        if not bid or bid in seen:
            raise LLMError(f"{path.name}: every backend needs its own id (got {bid!r})")
        seen.add(bid)
        adapter = str(b.get("adapter") or "")
        if adapter not in ai_adapters.ADAPTERS:
            raise LLMError(f"{path.name}: backend {bid} has unknown adapter {adapter!r}")
        if adapter == "cli" and b.get("cli") not in ("copilot", "gemini", "claude"):
            raise LLMError(f"{path.name}: backend {bid} needs cli: copilot, gemini or claude")
        if adapter != "cli" and not (b.get("apiKeyEnv") and b.get("model")):
            raise LLMError(f"{path.name}: backend {bid} needs a model and an apiKeyEnv")
        if adapter == "openai" and not b.get("baseUrl"):
            raise LLMError(f"{path.name}: backend {bid} needs a baseUrl")
        skills = {}
        for task_name, value in (b.get("skills") or {}).items():
            if task_name not in tasks:
                raise LLMError(f"{path.name}: backend {bid} has a skill for unknown {task_name}")
            skills[task_name] = _number(value, f"{bid}.skills.{task_name}")
        price = b.get("price") or {}
        backends.append(
            BackendSpec(
                id=bid,
                adapter=adapter,
                account=str(b.get("account") or ""),
                label=str(b.get("label") or bid),
                model=str(b.get("model") or ""),
                cli=str(b.get("cli") or ""),
                api_key_env=str(b.get("apiKeyEnv") or ""),
                base_url=str(b.get("baseUrl") or ""),
                web=bool(b.get("web")),
                web_tool=str(b.get("webTool") or ""),
                sandboxed=bool(b.get("sandboxed")),
                effort=str(b.get("effort") or ""),
                max_tokens=int(b.get("maxTokens") or 0),
                price_output=_number(price.get("output", 0), f"{bid}.price.output"),
                bias=_number(b.get("bias", 0), f"{bid}.bias"),
                skills=skills,
            )
        )
    fallbacks = (raw.get("router") or {}).get("maxFallbacks", 3)
    if isinstance(fallbacks, bool) or not isinstance(fallbacks, int) or fallbacks < 0:
        raise LLMError(f"{path.name}: router.maxFallbacks must be 0 or more")
    return tasks, backends, fallbacks


class Router:
    """Runs each task on the best backend that can take it, falling over to the next.

    Same run(prompt, web) shape as llm.Chain, plus the task name, which picks the skills.
    A backend found missing mid-run (its CLI or key gone) is skipped for the rest of the run.
    """

    name = AUTO

    def __init__(
        self,
        tasks: dict[str, Task],
        backends: list[BackendSpec],
        max_fallbacks: int = 3,
        adapters: dict | None = None,
    ):
        self.tasks, self.backends, self.max_fallbacks = tasks, backends, max_fallbacks
        self.adapters = adapters or ai_adapters.ADAPTERS
        self.calls: dict[str, int] = {}
        self.failures: dict[str, int] = {}
        self._missing: set[str] = set()
        self._lock = threading.Lock()

    @classmethod
    def load(cls, path: Path | None = None) -> Router:
        return cls(*load_config(path))

    def _task(self, task: str | None, web: bool) -> Task:
        if task is None:
            raise LLMError("the router needs the task's name")
        if task not in self.tasks:
            raise LLMError(f"no task {task!r} in the AI model list")
        found = self.tasks[task]
        if web and not found.web:  # a caller asking for web on a task listed without it
            return Task(found.name, True, found.untrusted, found.cost_weight)
        return found

    def ranked(self, task: str, web: bool = False) -> list[BackendSpec]:
        """The backends that can take this task here, best first."""
        t = self._task(task, web)
        able = [
            b
            for b in self.backends
            if t.name in b.skills
            and (b.web or not t.web)
            and (b.sandboxed or not t.untrusted)
            and b.id not in self._missing
            and not b.missing()
        ]
        order = {b.id: i for i, b in enumerate(self.backends)}
        return sorted(able, key=lambda b: (-b.score(t), order[b.id]))

    def _none_available(self, t: Task) -> LLMError:
        """What would let some backend take this task: the keys to set, the CLIs to install."""
        fits = [
            b
            for b in self.backends
            if t.name in b.skills and (b.web or not t.web) and (b.sandboxed or not t.untrusted)
        ]
        keys = sorted({b.api_key_env for b in fits if b.adapter != "cli"})
        clis = sorted({b.cli for b in fits if b.adapter == "cli"})
        need = " (it searches the web)" if t.web else ""
        options = []
        if keys:
            options.append(f"set {' or '.join(keys)} in .env")
        if clis:
            options.append(f"install and sign in to the {' or '.join(clis)} CLI")
        how = ", or ".join(options) or "add a backend for it to the AI model list"
        return LLMError(f"no AI model here can do {t.name}{need}: {how}")

    def run(self, prompt: str, web: bool = False, task: str | None = None) -> str:
        t = self._task(task, web)
        ranked = self.ranked(t.name, web)
        if not ranked:
            raise self._none_available(t)
        errors: list[str] = []
        failed = 0
        for b in ranked:
            with self._lock:
                self.calls[b.id] = self.calls.get(b.id, 0) + 1
            try:
                out = self.adapters[b.adapter](b, prompt, t.web)
                extract_json(out)  # only accept answers we can parse, as Chain does
                return out
            except LLMError as e:
                with self._lock:
                    self.failures[b.id] = self.failures.get(b.id, 0) + 1
                    if isinstance(e, MissingError):
                        self._missing.add(b.id)
                errors.append(f"{b.label}: {e}")
                if not isinstance(e, LimitError | MissingError):
                    failed += 1
                    if failed > self.max_fallbacks:
                        break
        raise LLMError(f"every AI model failed at {t.name}: " + " | ".join(errors))

    def usage(self) -> str:
        if not self.calls:
            return "no AI calls"
        return ", ".join(
            f"{n} {c} calls" + (f" ({self.failures[n]} failed)" if self.failures.get(n) else "")
            for n, c in self.calls.items()
        )


def backend_for(spec: str, model: str | None = None) -> Router | Chain:
    """The AI backend for an --llm value: 'auto' routes by task; anything else is the CLI
    fallback chain it names ('copilot,claude'). 'none' is the caller's to handle."""
    if spec.strip().lower() == AUTO:
        if model:
            raise LLMError("--model picks a model for an --llm chain; drop it for --llm auto")
        return Router.load()
    return Chain.parse(spec, model)
