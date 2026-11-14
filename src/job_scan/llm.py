"""LLM helpers that shell out to a logged-in CLI (Claude Code, Copilot or Gemini).

Three jobs, each where a model beats regex:
- classify(): decide which prefiltered titles really fit the target roles, and their level.
- enrich(): read descriptions for deadlines and required application materials.
- scan_site(): browse a careers site that has no public job API and list matching postings.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass

from .models import CATEGORIES, Job

TARGET_ROLES = (
    "Forward-deployed engineer (highest priority; also deployment engineer/strategist, "
    "field/solutions engineers who build AI systems on-site with customers), Applied AI/ML "
    "engineer or scientist, AI engineer (LLM/GenAI/agents), ML engineer (incl. MLOps), "
    "AI automation engineer or specialist, and closely similar hands-on AI/ML building roles."
)


class LLMError(RuntimeError):
    pass


BACKENDS = ("copilot", "gemini", "claude")
DEFAULT_CHAIN = "copilot,gemini,claude"  # Claude last: only used when the others fail
DEFAULT_MODELS = {"copilot": "gpt-6.1-sol", "gemini": "gemini-3.8-flash-medium"}
ARGV_PROMPT_LIMIT = 30_000  # Windows caps a command line at 32,767 characters


def _find_gemini() -> tuple[str, str] | None:
    """Gemini via the Antigravity CLI (`agy`) if present, else the Gemini CLI."""
    agy = shutil.which("agy") or shutil.which("agy.exe")
    if not agy:
        home = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share")
        for cand in (os.path.join(home, "agy", "bin", "agy.exe"),
                     os.path.join(home, "agy", "bin", "agy")):  # fmt: skip
            if os.path.exists(cand):
                agy = cand
                break
    if agy:
        return "agy", agy
    gem = shutil.which("gemini")
    return ("gemini-cli", gem) if gem else None


@dataclass
class Backend:
    name: str  # copilot | gemini | claude
    model: str | None = None
    timeout: int = 600

    @property
    def supports_web(self) -> bool:
        # agy can't be limited to web tools only, so it never browses.
        return self.name in ("copilot", "claude")

    def _cmd(self, web: bool) -> tuple[list[str], bool]:
        """Return (argv, prompt_via_stdin)."""
        model = self.model or DEFAULT_MODELS.get(self.name)
        if self.name == "claude":
            exe = shutil.which("claude")
            if not exe:
                raise LLMError("'claude' CLI not found on PATH")
            cmd = [exe, "-p", "--output-format", "text", "--no-session-persistence"]
            tools = "WebFetch,WebSearch" if web else ""
            cmd += ["--tools", tools] + (["--allowedTools", tools] if web else [])
            return cmd + (["--model", model] if model else []), True
        if self.name == "copilot":
            exe = shutil.which("copilot")
            if not exe:
                raise LLMError("'copilot' CLI not found on PATH")
            cmd = [exe, "-s", "--no-ask-user", "--no-custom-instructions"]
            if web:
                cmd += ["--available-tools", "web_fetch", "--allow-tool", "web_fetch",
                        "--allow-all-urls"]  # fmt: skip
            else:
                cmd += ["--available-tools="]  # no tools at all
            return cmd + (["--model", model] if model else []), True
        if self.name == "gemini":
            found = _find_gemini()
            if not found:
                raise LLMError("no Gemini CLI found (agy or gemini)")
            kind, exe = found
            if kind == "agy":
                return [exe, "--model", model, "--print-timeout", f"{self.timeout}s", "-p"], False
            return [exe, "--output-format", "text", "--model", model, "-p"], False
        raise LLMError(f"Unknown LLM backend '{self.name}'")

    def run(self, prompt: str, web: bool = False) -> str:
        if web and not self.supports_web:
            raise LLMError(f"{self.name} backend doesn't browse")
        cmd, via_stdin = self._cmd(web)
        stdin = prompt
        if not via_stdin:
            if len(prompt) > ARGV_PROMPT_LIMIT:
                raise LLMError(f"prompt too long for {self.name} ({len(prompt)} chars)")
            cmd.append(prompt)
            stdin = None
        exe = cmd[0]
        if os.name == "nt" and exe.lower().endswith((".cmd", ".bat", ".ps1")):
            cmd = (
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", *cmd]
                if exe.lower().endswith(".ps1")
                else ["cmd", "/c", *cmd]
            )
        try:
            proc = subprocess.run(
                cmd,
                input=stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise LLMError(f"{self.name} timed out after {self.timeout}s") from e
        if proc.returncode != 0:
            err = (proc.stderr.strip() or proc.stdout.strip())[:500]
            raise LLMError(f"{self.name} exited {proc.returncode}: {err}")
        if not proc.stdout.strip():
            raise LLMError(f"{self.name} returned nothing")
        return proc.stdout


class Chain:
    """Try backends in order; fall through on a failed call or output without JSON.

    A backend whose CLI is missing is dropped for the rest of the run. Counts calls per backend
    so the run summary shows how much each was used.
    """

    def __init__(self, backends: list[Backend]):
        if not backends:
            raise LLMError("no LLM backends given")
        self.backends = backends
        self.calls: dict[str, int] = {b.name: 0 for b in backends}
        self.failures: dict[str, int] = {b.name: 0 for b in backends}
        self._missing: set[str] = set()
        self._lock = threading.Lock()

    @classmethod
    def parse(cls, spec: str, model: str | None = None) -> Chain:
        """'copilot,gemini:gemini-3.8-flash-high,claude' -> Chain. --model applies to the first."""
        backends = []
        for i, part in enumerate(p.strip() for p in spec.split(",") if p.strip()):
            name, _, m = part.partition(":")
            if name not in BACKENDS:
                raise LLMError(f"unknown LLM '{name}' (choose from {', '.join(BACKENDS)})")
            backends.append(Backend(name, m or (model if i == 0 else None)))
        return cls(backends)

    @property
    def name(self) -> str:
        return ",".join(b.name for b in self.backends)

    def run(self, prompt: str, web: bool = False) -> str:
        errors = []
        for b in self.backends:
            if b.name in self._missing or (web and not b.supports_web):
                continue
            with self._lock:
                self.calls[b.name] += 1
            try:
                out = b.run(prompt, web=web)
                extract_json(out)  # only accept answers we can parse
                return out
            except LLMError as e:
                with self._lock:
                    self.failures[b.name] += 1
                    if "not found" in str(e):
                        self._missing.add(b.name)
                errors.append(f"{b.name}: {e}")
        raise LLMError("all LLM backends failed: " + " | ".join(errors))

    def usage(self) -> str:
        return ", ".join(
            f"{n} {c} calls" + (f" ({self.failures[n]} failed)" if self.failures[n] else "")
            for n, c in self.calls.items()
        )


def extract_json(text: str):
    """Pull the first JSON object or array out of model output (tolerates prose and fences)."""
    fenced = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fenced:
        text = fenced.group(1)
    starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
    if not starts:
        raise LLMError(f"No JSON in model output: {text[:200]!r}")
    start = min(starts)
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(text[start:])
    except json.JSONDecodeError as e:
        raise LLMError(f"Bad JSON from model: {e}") from e
    return obj


def classify(jobs: list[Job], backend: Backend | Chain, batch: int = 40) -> list[Job]:
    """Return the jobs the model accepts, with category/level/reason filled in."""
    kept: list[Job] = []
    for i in range(0, len(jobs), batch):
        chunk = jobs[i : i + batch]
        lines = []
        for n, j in enumerate(chunk):
            snippet = re.sub(r"\s+", " ", j.description)[:350]
            lines.append(f"{n} | {j.company} | {j.title} | {j.location} | {snippet}")
        prompt = (
            "You screen job postings for an early-career candidate (new grad, 0-3 years).\n"
            f"Target roles: {TARGET_ROLES}\n\n"
            "For each posting below decide:\n"
            "- match: true only if the job is primarily one of the target roles (hands-on "
            "building/deploying AI/ML systems). Not pure research scientist PhD roles unless "
            "applied, not sales/account roles, not generic SWE with no AI/ML focus, not data "
            "analyst, not hardware unless ML-focused.\n"
            "- level: 'entry' (new grad / 0-2 yrs / I / Associate), 'mid' (II / 2-4 yrs, or "
            "unlabelled), 'senior' (5+ yrs, senior/staff/lead), 'intern'.\n"
            f"- category: one of {list(CATEGORIES)}.\n"
            "- reason: under 12 words.\n\n"
            'Reply with ONLY a JSON array: [{"id": 0, "match": true, "level": "entry", '
            '"category": "FDE", "reason": "..."}]\n\n'
            "Postings (id | company | title | location | description start):\n" + "\n".join(lines)
        )
        verdicts = extract_json(backend.run(prompt))
        if isinstance(verdicts, dict):
            verdicts = verdicts.get("results") or verdicts.get("jobs") or []
        for v in verdicts:
            try:
                job = chunk[int(v["id"])]
            except (KeyError, ValueError, IndexError, TypeError):
                continue
            job.level = str(v.get("level", "")).lower()
            job.category = v.get("category") if v.get("category") in CATEGORIES else "Similar"
            job.reason = str(v.get("reason", ""))
            if v.get("match") and job.level in ("entry", "mid"):
                kept.append(job)
    return kept


def enrich(jobs: list[Job], backend: Backend | Chain, batch: int = 5) -> None:
    """Fill deadline and materials from descriptions, in place."""
    todo = [j for j in jobs if j.description]
    for i in range(0, len(todo), batch):
        chunk = todo[i : i + batch]
        blocks = [
            f"### id {n}: {j.title} at {j.company}\n{j.description[:3000]}"
            for n, j in enumerate(chunk)
        ]
        prompt = (
            "For each job description below, extract:\n"
            "- deadline: the application deadline as YYYY-MM-DD if one is explicitly stated, "
            'else "" (do not guess; a start date is not a deadline).\n'
            "- materials: documents the applicant must submit, from: Resume, Cover Letter, "
            "References, Transcript, Portfolio, Writing Sample, Security Clearance. Always "
            "include Resume. Only add others when the text asks for them (clearance only if "
            "it must already be held or obtained).\n\n"
            'Reply with ONLY a JSON array: [{"id": 0, "deadline": "", "materials": ["Resume"]}]'
            "\n\n" + "\n\n".join(blocks)
        )
        try:
            results = extract_json(backend.run(prompt))
        except LLMError:
            continue  # rule-based values already set stay in place
        for r in results if isinstance(results, list) else []:
            try:
                job = chunk[int(r["id"])]
            except (KeyError, ValueError, IndexError, TypeError):
                continue
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(r.get("deadline", ""))):
                job.deadline = r["deadline"]
            mats = [m for m in r.get("materials") or [] if isinstance(m, str)]
            if mats:
                # Keep anything the ATS form already told us (e.g. Greenhouse), add the rest.
                for m in mats:
                    if not any(x.split(" (")[0] == m for x in job.materials):
                        job.materials.append(m)


def scan_site(
    company: str, careers_url: str, backend: Backend | Chain, hint: str = ""
) -> list[Job]:
    """Have the model browse a careers site and list candidate postings."""
    prompt = (
        f"Find open job postings at {company} on its official careers site: {careers_url}\n"
        f"{hint}\n"
        f"Look for roles matching: {TARGET_ROLES}\n"
        "Search the site for keywords such as: forward deployed, machine learning, AI engineer, "
        "applied AI, ML engineer, LLM, generative AI, AI automation. Use the site's own search "
        "or job-search URLs; you may also use web search restricted to the company's careers "
        "domain. Only include postings you actually saw on the company's careers site or its "
        "ATS, with a direct link to the posting. Include entry and mid level; skip internships "
        "and senior/staff/principal/lead/manager roles. Return at most 40.\n\n"
        "Reply with ONLY a JSON array (empty if none): "
        '[{"title": "", "location": "", "url": "", "deadline": "", "materials": ["Resume"], '
        '"summary": "two sentences from the posting"}]'
    )
    items = extract_json(backend.run(prompt, web=True))
    if isinstance(items, dict):
        items = items.get("jobs") or []
    jobs = []
    for it in items:
        if not isinstance(it, dict) or not it.get("title") or not it.get("url"):
            continue
        if not str(it["url"]).startswith("http"):
            continue
        deadline = str(it.get("deadline") or "")
        jobs.append(
            Job(
                company=company,
                title=str(it["title"]).strip(),
                url=str(it["url"]).strip(),
                location=str(it.get("location") or ""),
                description=str(it.get("summary") or ""),
                source="llm",
                job_id=f"llm:{it['url']}",
                deadline=deadline if re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline) else "",
                materials=[m for m in it.get("materials") or [] if isinstance(m, str)]
                or ["Resume"],
            )
        )
    return jobs
