"""Prompt files for the apply agent, read and filled in exactly as the prompt-library MCP
server does, so a prompt behaves the same whether you run it by hand or job-pipeline runs it."""

from __future__ import annotations

import difflib
import hashlib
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
    # The prompts this one draws on (frontmatter `uses:`), each with the arguments to fill it
    # in with: compose adds them after its body, since the agent can't fetch them itself.
    uses: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()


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
        if not isinstance(meta, dict):
            meta = {}
        uses = _uses(meta.get("uses"))
    except (OSError, ValueError, yaml.YAMLError) as e:  # ValueError: e.g. a date of Feb 30
        raise PromptError(f"Can't read prompt {path}: {e}") from e
    # node's basename(file, ".md") strips only a lowercase ".md", and never the whole name
    stem = path.name.removesuffix(".md") or path.name
    name = _name(meta.get("name") or stem)
    body = body.strip()
    return Prompt(name, path, body, _arguments(meta.get("arguments"), body), bundled, uses)


def _name(value: object) -> str:
    """A prompt name as the server lists it: trimmed, each run of whitespace a "-"."""
    return re.sub(r"\s+", "-", str(value).strip())


def _uses(value: object) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """`uses:` as a list of prompt names, or a mapping of each name to the arguments it is
    filled in with (text values). The prompt server ignores it; anything else is an error, so
    a typo can't silently drop the prompt it names."""
    if value is None:
        return ()
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple((_name(v), ()) for v in value)
    if not isinstance(value, dict):
        raise ValueError("uses must be a list of prompt names or a mapping of name to arguments")
    found = []
    for name, args in value.items():
        args = {} if args is None else args
        if not isinstance(args, dict) or not all(
            isinstance(v, str | int | float) for v in args.values()
        ):
            raise ValueError(f"uses: {name}'s arguments must be a mapping of name to text")
        found.append((_name(name), tuple((str(k), str(v)) for k, v in args.items())))
    return tuple(found)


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


# Bundled prompts that are adaptations of the prompt library's, not copies: they keep
# job-pipeline's run note, packet folder and one-page check, so they can't match the library's
# text. Each maps to text_digest of the library file it was last ported from, so
# compare_bundled can tell when that file has changed since. After porting a change, record the
# digest `job-pipeline check-prompts` prints.
ADAPTED: dict[str, str] = {
    "cover-letter": "b8e84ae454c93d278968c49b6d2de96160c3a8ee729f95500c6227d287514d3a",
    "tailor-resume": "c5ca821d4c1dc23ab8acb069f99a2003de690133fdb9593264fc1b465681f3e6",
}

# compare_bundled's states that mean a bundled prompt is in step with your folder
IN_STEP = ("same", "adapted", "not in folder")


@dataclass(frozen=True)
class Comparison:
    """How one bundled prompt compares with the same-named prompt in your prompts folder."""

    name: str
    # same, differs, adapted (library copy unchanged since the port), source changed (it has
    # changed), not in folder, or unreadable (your folder's file can't be loaded)
    state: str
    bundled: Path
    library: Path | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.state in IN_STEP


def _text(path: Path) -> str:
    """A prompt file's text as compared: without a BOM, Windows line endings or trailing
    whitespace, so a checkout's line endings never count as a difference."""
    raw = path.read_bytes().decode("utf-8", errors="replace").removeprefix("\ufeff")
    return raw.replace("\r\n", "\n").rstrip()


def text_digest(path: Path) -> str:
    """The SHA-256 of a prompt file's compared text, as ADAPTED records it."""
    return hashlib.sha256(_text(path).encode("utf-8")).hexdigest()


def compare_bundled(
    folder: Path,
    shipped: Mapping[str, Prompt] | None = None,
    adapted: Mapping[str, str] | None = None,
) -> list[Comparison]:
    """Each bundled prompt (by name) against the prompt of that name in folder, found as find
    finds it: whether the copy is the same, or for one in adapted, whether the library file it
    was ported from is unchanged. Reads only; a folder that isn't one is a PromptError."""
    if not folder.is_dir():
        what = "isn't a folder" if folder.exists() else "doesn't exist"
        raise PromptError(f"the prompts folder {folder} {what}")
    shipped = bundled_prompts() if shipped is None else shipped
    adapted = ADAPTED if adapted is None else adapted
    found, failed = _scan(folder, bundled=False)
    results = []
    for name in sorted(shipped):
        mine = shipped[name].path
        if error := failed.get(name):
            results.append(Comparison(name, "unreadable", mine, detail=str(error)))
            continue
        if (theirs := found.get(name)) is None:
            results.append(Comparison(name, "not in folder", mine))
            continue
        lib = theirs.path
        if name in adapted:
            digest = text_digest(lib)
            if digest == adapted[name]:
                results.append(Comparison(name, "adapted", mine, lib))
            else:
                detail = (
                    f"{lib} changed since the bundled adaptation was ported: port the change, "
                    f"then record {digest} in prompts.ADAPTED"
                )
                results.append(Comparison(name, "source changed", mine, lib, detail))
            continue
        a, b = _text(mine).split("\n"), _text(lib).split("\n")
        if a == b:
            results.append(Comparison(name, "same", mine, lib))
            continue
        line = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), None)
        line = min(len(a), len(b)) if line is None else line
        detail = f"first differs at line {line + 1} of {lib}"
        results.append(Comparison(name, "differs", mine, lib, detail))
    return results


def bundled_diff(comparison: Comparison) -> str:
    """A unified diff from the bundled prompt to your folder's copy (blank without one)."""
    if comparison.library is None:
        return ""
    return "".join(
        difflib.unified_diff(
            (_text(comparison.bundled) + "\n").splitlines(keepends=True),
            (_text(comparison.library) + "\n").splitlines(keepends=True),
            f"bundled/{comparison.bundled.name}",
            str(comparison.library),
        )
    )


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


def compose(
    prompt: Prompt, values: Mapping[str, str] | None, folder: Path | None
) -> tuple[str, list[Prompt]]:
    """The prompt rendered with values, then each prompt it uses (found as find does, filled
    in with the arguments its `uses:` gives) in a section of its own, and the used prompts.
    Only one level deep: a used prompt's own `uses:` is not followed."""
    parts = [render(prompt, values)]
    used = []
    for name, args in prompt.uses:
        other = find(name, folder)
        used.append(other)
        parts.append(
            f"## The {other.name} prompt\n\n"
            "The prompt above uses this one; where the two differ, the prompt above wins.\n\n"
            f"<{other.name}_prompt>\n{render(other, dict(args))}\n</{other.name}_prompt>"
        )
    return "\n\n".join(parts), used


def prompts_dir(root: Path, environ: Mapping[str, str] | None = None) -> Path | None:
    """Your prompts folder: JOB_PIPELINE_PROMPTS_DIR, else PROMPTS_DIR (the prompt server's own
    setting), relative to the project unless absolute. None when neither is set."""
    env = os.environ if environ is None else environ
    for var in ("JOB_PIPELINE_PROMPTS_DIR", "PROMPTS_DIR"):
        if value := (env.get(var) or "").strip():
            return root / Path(value).expanduser()
    return None
