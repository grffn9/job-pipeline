"""Prompt files for the apply agent, read and filled in exactly as the prompt-library MCP
server does, so a prompt behaves the same whether you run it by hand or job-pipeline runs it."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

import yaml

_FRONTMATTER = re.compile(r"\A\ufeff?---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_-]*)\s*\}\}")


class PromptError(ValueError):
    """A prompt that can't be found, read or filled in."""


@dataclass(frozen=True)
class Argument:
    name: str
    required: bool = False
    description: str = ""


@dataclass(frozen=True)
class Prompt:
    name: str
    path: Path
    body: str
    arguments: tuple[Argument, ...]
    bundled: bool = False  # shipped with job-pipeline rather than found in your prompts folder


def load(path: Path, bundled: bool = False) -> Prompt:
    """Parse one prompt file: optional YAML frontmatter, then the body. Bytes that aren't
    UTF-8 become U+FFFD, as node's readFile does."""
    try:
        raw = path.read_bytes().decode("utf-8", errors="replace")
        meta: object = {}
        body = raw.removeprefix("\ufeff")
        if m := _FRONTMATTER.match(raw):
            meta = yaml.safe_load(m.group(1))
            body = raw[m.end() :]
    except (OSError, ValueError, yaml.YAMLError) as e:  # ValueError: e.g. a date of Feb 30
        raise PromptError(f"Can't read prompt {path}: {e}") from e
    if not isinstance(meta, dict):
        meta = {}
    # node's basename(file, ".md") strips only a lowercase ".md", and never the whole name
    stem = path.name.removesuffix(".md") or path.name
    name = _name(meta.get("name") or stem)
    body = body.strip()
    return Prompt(name, path, body, _arguments(meta.get("arguments"), body), bundled)


def _name(value: object) -> str:
    """A prompt name as the server lists it: trimmed, each run of whitespace a "-"."""
    return re.sub(r"\s+", "-", str(value).strip())


def _arguments(declared: object, body: str) -> tuple[Argument, ...]:
    """Declared arguments first, then each undeclared {{placeholder}} as optional."""
    args = []
    for item in declared if isinstance(declared, list) else ():
        a = item if isinstance(item, dict) else {}  # node reads a bare entry as nameless
        args.append(
            Argument(str(a.get("name")), bool(a.get("required")), str(a.get("description") or ""))
        )
    names = {a.name for a in args}
    for placeholder in _PLACEHOLDER.findall(body):
        if placeholder not in names:
            names.add(placeholder)
            args.append(Argument(placeholder))
    return tuple(args)


def scan(folder: Path, bundled: bool = False) -> dict[str, Prompt]:
    """Every prompt under folder by name: .md files in any case, at any depth, except those
    whose file name starts with "_". The first by path wins a name; unreadable files are
    skipped."""
    return _scan(folder, bundled)[0]


def _scan(folder: Path, bundled: bool) -> tuple[dict[str, Prompt], dict[str, PromptError]]:
    """scan's prompts, plus why each skipped file failed to load, by the name its file name
    gives it (its frontmatter, which may name it otherwise, is what couldn't be read)."""
    files = [
        Path(dirpath, f)
        for dirpath, _, filenames in os.walk(folder)
        for f in filenames
        if f.lower().endswith(".md") and not f.startswith("_")
    ]
    found: dict[str, Prompt] = {}
    failed: dict[str, PromptError] = {}
    for path in sorted(files, key=str):  # by full path, like the server's sort()
        try:
            prompt = load(path, bundled)
        except PromptError as e:
            failed.setdefault(_name(path.name.removesuffix(".md") or path.name), e)
            continue
        found.setdefault(prompt.name, prompt)
    return found, failed


def bundled_prompts() -> dict[str, Prompt]:
    """The generic prompts shipped with job-pipeline, for when you have no prompt library."""
    with resources.as_file(resources.files("job_pipeline") / "prompt_files") as folder:
        return scan(folder, bundled=True)


def find(name: str, folder: Path | None) -> Prompt:
    """The prompt called name: from your prompts folder when it has one, else the bundled
    one of that name. A folder that is set must exist, and a file in it that would be the
    prompt but can't be loaded is an error: either way the bundled prompt would hide a
    mistake behind a generic letter or resume."""
    if folder is not None:
        if not folder.is_dir():
            what = "isn't a folder" if folder.exists() else "doesn't exist"
            raise PromptError(
                f"the prompts folder {folder} {what} (JOB_PIPELINE_PROMPTS_DIR or PROMPTS_DIR)"
            )
        found, failed = _scan(folder, bundled=False)
        if prompt := found.get(name):
            return prompt
        if error := failed.get(name):
            raise PromptError(f"Prompt '{name}' in {folder} can't be loaded: {error}")
    shipped = bundled_prompts()
    if prompt := shipped.get(name):
        return prompt
    if folder is None:
        where = "no prompts folder set (JOB_PIPELINE_PROMPTS_DIR or PROMPTS_DIR)"
    else:
        where = f"it isn't in {folder}"
    raise PromptError(
        f"No prompt named '{name}': {where}, and job-pipeline's bundled prompts are "
        f"{', '.join(sorted(shipped)) or 'missing'}"
    )


def render(prompt: Prompt, values: Mapping[str, str] | None = None) -> str:
    """The body with every {{placeholder}} replaced by its value (blank when not given)."""
    values = values or {}
    missing = [
        a.name for a in prompt.arguments if a.required and not (values.get(a.name) or "").strip()
    ]
    if missing:
        raise PromptError(f"Missing required argument(s): {', '.join(missing)}")
    return _PLACEHOLDER.sub(lambda m: values.get(m.group(1)) or "", prompt.body)


def prompts_dir(root: Path, environ: Mapping[str, str] | None = None) -> Path | None:
    """Your prompts folder: JOB_PIPELINE_PROMPTS_DIR, else PROMPTS_DIR (the prompt server's own
    setting), relative to the project unless absolute. None when neither is set."""
    env = os.environ if environ is None else environ
    for var in ("JOB_PIPELINE_PROMPTS_DIR", "PROMPTS_DIR"):
        if value := (env.get(var) or "").strip():
            return root / Path(value).expanduser()
    return None
