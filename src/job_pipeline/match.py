"""Rule-based filtering: a cheap, broad prefilter before the LLM, and a fallback classifier.

The prefilter errs toward recall (the LLM removes false positives). Seniority and internship
exclusions are applied here because titles state them reliably.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .models import Job

_AI = (
    r"\bai\b|\ba\.i\.|\bml\b|machine[- ]learning|artificial intelligence|deep learning|\bllms?\b"
    r"|gen(?:erative)?[- ]?ai|\bnlp\b|natural language|computer vision|\bmlops\b|\bagents?\b"
    r"|agentic|intelligent automation|\bai/ml\b|\bml/ai\b|neural|reinforcement learning"
    r"|foundation model|inference|applied (?:ai|ml|research|scien)"
)
_FDE = r"forward[- ]deployed|\bfde\b|deployment (?:engineer|strategist)|deployed engineer"
_AUTOMATION = r"automation"
_ENG = (
    r"engineer|developer|scientist|research|deploy|solutions?|architect|specialist"
    r"|consultant|strategist|technical staff|\bmts\b"
)
_SENIOR = (
    r"\b(?:senior|sr\.?|staff|principal|lead|leader|manager|director|head|vp|vice president"
    r"|chief|distinguished|fellow|executive)\b"
    r"|\b(?:iii|iv|v)\b|\b(?:engineer|scientist|developer)\s*(?:3|4|5)\b|\blevel\s*(?:3|4|5)\b"
)
# "Member of Technical Staff" is a job title used at every level: its "Staff" is no level.
_MEMBER_OF_STAFF = (
    r"\bmembers?,?\s+(?:of\s+)?(?:the\s+)?(?:product\s*(?:/|&|and)\s*)?technical\s+staff\b"
    r"|\btechnical\s+staff\s+members?\b"
)
_INTERN = (
    r"\bintern(?:ship)?s?\b|\bco-?op\b|\bapprentice|\bsummer (?:20\d\d|student)|\bphd resident"
)

AI_RE = re.compile(_AI, re.I)
FDE_RE = re.compile(_FDE, re.I)
AUTO_RE = re.compile(_AUTOMATION, re.I)
ENG_RE = re.compile(_ENG, re.I)
SENIOR_RE = re.compile(_SENIOR, re.I)
INTERN_RE = re.compile(_INTERN, re.I)
MEMBER_OF_STAFF_RE = re.compile(_MEMBER_OF_STAFF, re.I)

_ACCENTS = re.compile(r"[\u0300-\u036f]")  # not the marks other scripts spell words with
_TRADEMARKS = re.compile(r"[\u2120\u2122]")  # NFKD would spell these out: "iOS™" is no "iostm"
_LATIN = r"a-z0-9\u00df-\u02af"  # Latin letters and digits, once folded
_SIGNED = re.compile(rf"(?<![{_LATIN}])([a-z](?:\+\+|#))")  # "C++", "C#", "F#"
# Japanese and others write no space beside a Latin word ("AIエンジニア"), so it ends there.
_WORD = re.compile(rf"[{_LATIN}]+|[^\s{_LATIN}]+")


def fold(text: str) -> str:
    """text in one case and one Unicode form: no Latin accents, and full-width letters as
    plain ones."""
    text = _ACCENTS.sub("", unicodedata.normalize("NFKD", _TRADEMARKS.sub(" ", text)))
    return unicodedata.normalize("NFC", text.casefold())


def title_words(text: str) -> list[str]:
    """The words of a title in any script, folded and in order. Punctuation only separates
    them, except in names like C++ and C#, which are not C."""
    out: list[str] = []
    for n, part in enumerate(_SIGNED.split(fold(text))):
        if n % 2:  # what _SIGNED found
            out.append(part)
            continue
        # A combining mark is part of its word ("इंजीनियर"), though isalnum() is False for it.
        kept = "".join(
            ch if ch.isalnum() or unicodedata.category(ch)[0] == "M" else " " for ch in part
        )
        out += [w for w in _WORD.findall(kept) if any(map(str.isalnum, w))]
    return out


def excluded_level(title: str, level: str = "", within: str = "") -> str | None:
    """Return why a title is out of scope for a search at this level (a LEVELS value; "" is
    today's early-career search, "any" accepts every level), or None if it's in. Words of
    within, the survey title the posting matched, never count as a level ("Product Manager" is
    no manager's job), nor does the "Staff" of "Member of Technical Staff"."""
    if level == "any":
        return None
    title, within = fold(title), fold(within)
    t, members = MEMBER_OF_STAFF_RE.subn(" ", title)
    if members:  # so a "Staff" left in the title is a level, even when within has the phrase too
        within = MEMBER_OF_STAFF_RE.sub(" ", within)
    for word in re.findall(r"[A-Za-z0-9]+", within):
        t = re.sub(rf"\b{re.escape(word)}s?\b", " ", t, flags=re.I)
    if INTERN_RE.search(t) and level != "internship":
        return "internship"
    if SENIOR_RE.search(t) and level not in ("senior", "lead"):
        return "senior"
    return None


def _ai_title(t: str, ai_native: bool) -> bool:
    """Today's AI/ML/FDE title screen. AI-native companies get every engineering title."""
    if FDE_RE.search(t) or AI_RE.search(t):
        return True
    if AUTO_RE.search(t) and ENG_RE.search(t):
        return True
    return ai_native and bool(ENG_RE.search(t))


_AGENT_RE = re.compile(r"\bagents?\b", re.I)


def _ai_role(title: str) -> bool:
    """Whether a wanted job title asks for AI/ML/FDE work (see _ai_title), where "agent" counts
    only next to engineering words ("AI Agent Engineer", not "Insurance Agent")."""
    if _ai_title(_AGENT_RE.sub(" ", title), False):
        return True
    return bool(_AGENT_RE.search(title) and ENG_RE.search(title))


# --- what the setup survey asks for: its job titles and experience level ---

LEVELS = ("internship", "entry", "mid", "senior", "lead", "any")  # the survey's experience answers
# The classifier's levels each survey level accepts ("": no survey, today's search).
ACCEPTED_LEVELS = {
    "": ("entry", "mid"),
    "internship": ("intern",),
    "entry": ("entry", "mid"),
    "mid": ("mid",),
    "senior": ("senior",),
    "lead": ("lead", "senior"),
    "any": ("intern", "entry", "mid", "senior", "lead", "unknown"),
}
LEVEL_TEXT = {
    "internship": "an internship, co-op, or apprenticeship",
    "entry": "an entry-level role (0-2 years)",
    "mid": "a mid-level role (2-5 years)",
    "senior": "a senior role (5+ years)",
    "lead": "a lead, manager or director role",
    "any": "a role at any experience level",
}
QUERY_LIMIT = 25  # keyword searches a large board gets per company
_STOP_WORDS = {"a", "an", "and", "of", "the", "for", "in", "to", "with", "at", "on", "or"}


def _words(text: str) -> set[str]:
    """A title's words, lower case and singular, without filler ("and", "of")."""
    out = set()
    for w in title_words(text):
        if w in _STOP_WORDS:
            continue
        out.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def is_variant(variant: str, title: str) -> bool:
    """Whether variant is another way of writing title that a scan may also match: other words
    (not the same words, nor only some of them, which is a broader role), and no level the
    title doesn't name ("Sr. Accountant" for "Accountant"). "Staff" counts as a title, not a
    level: "Staff Accountant" is an entry role."""
    want, words = _words(title), _words(variant)
    if not words or words == want or words < want:
        return False
    if excluded_level(title):
        return True  # the title names its level itself
    return not excluded_level(re.sub(r"\bstaff\b", " ", fold(variant)), within=title)


AI_FIELD = "AI / Machine Learning"
FIELD_TITLES: dict[str, tuple[str, ...]] = {
    "Software Engineering": ("software engineer", "backend engineer", "frontend engineer"),
    AI_FIELD: ("machine learning engineer", "ai engineer", "applied scientist"),
    "Data Science & Analytics": ("data scientist", "data analyst", "data engineer"),
    "Product Management": ("product manager", "product owner"),
    "Design (UX / UI)": ("product designer", "ux designer", "ui designer"),
    "DevOps & Cloud": ("devops engineer", "site reliability engineer", "cloud engineer"),
    "Cybersecurity": ("security engineer", "security analyst", "penetration tester"),
    "Hardware & Electrical Engineering": ("hardware engineer", "electrical engineer"),
    "Mechanical & Aerospace Engineering": ("mechanical engineer", "aerospace engineer"),
    "Finance & Banking": ("financial analyst", "accountant", "banker"),
    "Consulting": ("consultant", "associate consultant"),
    "Marketing": ("marketing manager", "marketing coordinator", "content marketer"),
    "Sales & Business Development": ("sales representative", "account executive"),
    "Healthcare": ("nurse", "medical assistant", "physical therapist"),
    "Biotech & Life Sciences": ("research scientist", "lab technician"),
    "Defense & Government": ("program analyst", "intelligence analyst"),
    "Operations & Supply Chain": ("operations manager", "supply chain analyst"),
    "Education": ("teacher", "instructor", "teaching assistant"),
    "Research": ("research assistant", "researcher"),
    "Creative, Arts & Media": ("graphic designer", "illustrator", "photographer", "video editor"),
    "Skilled Trades & Construction": (
        "carpenter",
        "electrician",
        "plumber",
        "hvac technician",
        "welder",
        "construction superintendent",
        "maintenance technician",
    ),
    "Manufacturing & Production": ("machinist", "quality inspector", "production supervisor"),
    "Transportation & Logistics": ("driver", "logistics coordinator", "dispatcher"),
    "Hospitality & Culinary": ("chef", "cook", "server"),
    "Legal & Compliance": ("paralegal", "compliance analyst", "attorney"),
    "Nonprofit & Social Services": ("case manager", "program coordinator", "social worker"),
}


@dataclass(frozen=True)
class Target:
    """The roles a person's setup survey asks for: job titles in their order, a LEVELS value
    ("" when unanswered: any experience level), and the other ways each title is
    written (variants: (title, (variant, ...)) pairs an AI drafted, none until then). With no
    titles at all it is today's AI/ML search at that level."""

    titles: tuple[str, ...]
    level: str = ""
    variants: tuple[tuple[str, tuple[str, ...]], ...] = ()
    ai_fields: bool | None = None  # set when titles came from survey fields: AI field chosen
    degree: str = ""  # the person's highest degree in their own words (qualify.degree_level)

    @property
    def ai(self) -> bool:
        """Whether the search keeps today's broader AI screen: no titles (today's AI/ML search,
        here at this target's level), or any title an AI/ML/FDE role. An "agent" outside
        engineering (an insurance, travel or real-estate agent) is no AI role. Titles that
        came from survey fields keep it only when an AI/ML field was chosen."""
        if self.ai_fields is not None:
            return self.ai_fields
        return not self.titles or any(_ai_role(t) for t in self.titles)

    @property
    def accepted_levels(self) -> tuple[str, ...]:
        return ACCEPTED_LEVELS.get(self.level or "any", ACCEPTED_LEVELS["any"])

    def _variants(self, title: str) -> tuple[str, ...]:
        return next((vs for t, vs in self.variants if t.lower() == title.lower()), ())

    def matched(self, title: str) -> tuple[str, str] | None:
        """(survey title, the words it matched by) for the first survey title whose every
        word, or every word of one of its variants, is in this posting title, in any order.
        Of those, the form with the most words ("Staff Accountant" over "Accountant"), whose
        words never count as a level."""
        have = _words(title)
        for t in self.titles:
            forms = [w for w in (t, *self._variants(t)) if (want := _words(w)) and want <= have]
            if forms:
                written = max(forms, key=lambda w: len(_words(w)))
                return t, t if written == t else f"{t} {written}"
        return None

    def title_match(self, title: str) -> str | None:
        """The survey title this posting title matches (see matched), or None."""
        hit = self.matched(title)
        return hit[0] if hit else None

    def within(self, title: str) -> str:
        """The words of the survey title (and variant) this posting matched, which never count
        as a level (see excluded_level); "" when it matches none."""
        hit = self.matched(title)
        return hit[1] if hit else ""

    def screen(self, title: str, ai_native: bool = False) -> bool:
        """The title prefilter for this target (see prefilter)."""
        level = self.level or "any"
        hit = self.matched(title)
        if hit:
            return not excluded_level(title, level, hit[1])
        return self.ai and _ai_title(title, ai_native) and not excluded_level(title, level)

    def rule_match(self, title: str) -> tuple[str, str] | None:
        """(category, level) from the title alone, when no LLM classifies: the survey title it
        matches (or today's AI category for an AI target), None when it isn't one or isn't at
        an internship level the survey asks for."""
        level = self.level or "any"
        intern = bool(INTERN_RE.search(fold(title)))
        if level != "any" and (level == "internship") != intern:
            return None
        category = self.title_match(title) or (rule_category(title) if self.ai else None)
        return (category, "intern" if intern else "unknown") if category else None

    def queries(self, broad: list[str]) -> list[str]:
        """Keyword searches for a board too large to list: the titles, the broad AI searches
        (broad) for an AI target, then the variants (each title's first, then each one's
        second...), each once, at most QUERY_LIMIT."""
        out: dict[str, str] = {}
        drafted = [self._variants(t) for t in self.titles]
        rounds = [vs[n] for n in range(max(map(len, drafted), default=0)) for vs in drafted
                  if n < len(vs)]  # fmt: skip
        for q in [*self.titles, *(broad if self.ai else []), *rounds]:
            out.setdefault(q.strip().lower(), q.strip())
        return [q for k, q in out.items() if k][:QUERY_LIMIT]


def target_for_prefs(prefs: object) -> Target | None:
    """The roles prefs.yaml asks for (its titles, most wanted first, and experience_level, as
    `prefs from-survey` writes them for any occupation), or None when it names neither (the
    scan then keeps today's AI/ML search at entry and mid level). Takes any object with those
    attributes, such as a prefs.Prefs. Titles with no experience_level impose no level
    restriction ("any"); an experience_level with no titles is today's AI/ML search at that
    level (a Target with no titles). Each carries the prefs' degree."""
    degree = getattr(prefs, "degree", "") or ""
    titles = tuple(t for t in getattr(prefs, "titles", ()) or () if isinstance(t, str) and t)
    wanted = getattr(prefs, "experience_level", "") or ""
    if not titles:
        fields = [f.strip() for f in getattr(prefs, "fields", ()) or () if isinstance(f, str)]
        fields = [f for f in fields if f]
        if fields:
            # a field outside the built-in list (free text) is its own title keyword
            keywords = tuple(dict.fromkeys(k for f in fields for k in FIELD_TITLES.get(f, (f,))))
            ai = any(f == AI_FIELD or (f not in FIELD_TITLES and _ai_role(f)) for f in fields)
            level = wanted if wanted in LEVELS else "any"
            return Target(keywords, level, ai_fields=ai, degree=degree)
        return Target((), wanted, degree=degree) if wanted in LEVELS else None
    return Target(titles, wanted if wanted in LEVELS else "any", degree=degree)


def prefilter(job: Job, ai_native: bool = False, target: Target | None = None) -> bool:
    """Broad title screen. Without a target: AI/ML/FDE titles at entry or mid level, and every
    engineering-type title at AI-native companies. With one: the survey's titles at its level
    (and the AI screen too when the survey asks for AI roles)."""
    if target is not None:
        return target.screen(job.title, ai_native)
    return not excluded_level(job.title) and _ai_title(job.title, ai_native)


def rule_category(title: str) -> str | None:
    """Best-effort category from the title alone (used when no LLM is available)."""
    t = title.lower()
    if FDE_RE.search(t):
        return "FDE"
    if AUTO_RE.search(t) and AI_RE.search(t):
        return "AI Automation"
    if re.search(r"applied (?:ai|ml|machine learning|scien)", t):
        return "Applied AI/ML"
    if re.search(r"machine[- ]learning|\bml\b|\bmlops\b", t) and ENG_RE.search(t):
        return "ML Engineer"
    if AI_RE.search(t) and ENG_RE.search(t):
        return "AI Engineer"
    return None


_MATERIALS = [
    (r"cover letter", "Cover Letter"),
    (r"transcript", "Transcript"),
    (r"\breferences?\b(?! to)", "References"),
    (r"portfolio|github profile|code samples?", "Portfolio"),
    (r"writing sample", "Writing Sample"),
]

_DEADLINE = re.compile(
    r"(?:deadline|apply by|applications? (?:due|close|accepted until)|closing date|posting end)"
    r"[^.\n]{0,40}?(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
    r" \d{1,2}(?:st|nd|rd|th)?,? \d{4})",
    re.I,
)


def rule_materials(description: str) -> list[str]:
    found = ["Resume"]
    for pattern, name in _MATERIALS:
        if re.search(pattern, description, re.I):
            found.append(name)
    return found


def rule_deadline(description: str) -> str:
    """Return the raw deadline text if the description states one, else ""."""
    m = _DEADLINE.search(description or "")
    return m.group(1) if m else ""


# --- Security clearance -------------------------------------------------------------------

_MENTION_RE = re.compile(
    r"clearance|\bts\s*/\s*sci\b|\bts-sci\b|polygraph|\btop\s+secret\b|\bactive\s+(?:ts|secret)\b",
    re.I,
)
_KIND = r"(?:(?:an?|any)\s+)?(?:(?:active|current|existing|security|government)\s+)*"
_NOT_REQUIRED = [
    # Field forms: "Security Clearance Type: None/Not Required", "Clearance Type: None".
    r"clearance[^:\n]{0,20}:\s*(?:none|not\s+required|n/?a|not\s+applicable)\b",
    r"\bno\s+" + _KIND + r"clearance\b",
    r"\bclearance\s+(?:is\s+)?not\s+(?:required|needed|necessary)\b",
    r"\b(?:does|do|will)\s*(?:not|n't)\s+(?:require|need)\b[^.;\n]{0,60}?clearance\b",
]
_NOT_REQUIRED_RE = re.compile("|".join(_NOT_REQUIRED), re.I)

# Prose patterns stay inside one sentence/line and never step over a negation.
_CL = r"(?:clearance|\bts\s*/\s*sci\b|\bts-sci\b|\btop\s+secret\b|\bsecret\b|\bsci\b)"
_CLP = rf"(?:{_CL}|\bpoly(?:graph)?\b)"  # "Active TS/SCI with Full Scope Polygraph required"
_HELD = r"\b(?:active|current|existing)\b"


def _gap(n: int) -> str:
    return rf"(?:(?!\bnot?\b|\bnor\b)[^.;\n]){{0,{n}}}?"


_ACTIVE = [
    r"\bcurrently\s+(?:possess(?:es)?|holds?|ha(?:ve|s)|maintains?)\b" + _gap(80) + _CL,
    r"\bmust\s+(?:already\s+|currently\s+)?(?:hold|have|possess|maintain)\b"
    + _gap(30)
    + _HELD
    + _gap(50)
    + _CL,
    r"\bmust\s+be\b" + _gap(40) + r"\bwith\s+(?:an?\s+)?" + _HELD + _gap(40) + _CL,
    r"(?<!no )(?<!not )"
    + _HELD
    + _gap(50)
    + _CLP
    + _gap(20)
    + r"\b(?:required|mandatory|a\s+must)\b",
    r"(?<!may )(?<!might )(?<!not )\brequir(?:e|es|ed|ing)\b" + _gap(150) + _HELD + _gap(40) + _CL,
    r"\bclearance\s+(?:is\s+)?required\s+(?:for|at|on|prior\s+to|before)\s+"
    r"(?:start|day\s*(?:one|1)|hire)\b(?!\s*:)",
]
_ACTIVE_RE = re.compile("|".join(_ACTIVE), re.I)

_NICE = (
    r"\b(?:preferred|a\s+plus|nice\s+to\s+have|desired|desirable|strongly\s+encouraged|a\s+bonus"
    r"|advantageous|beneficial)\b"
)
_CL_NICE = _CL + r"(?:(?!requir|must)[^.;,\n]){0,40}?" + _NICE  # "TS/SCI is preferred"
_NICE_HELD = _NICE + _gap(40) + _HELD + _gap(40) + _CL  # "Preferred: active TS/SCI"
_IMMIGRATION = r"(?:\bvisas?\b|\bh-?1b\b|work\s+auth|green\s+card|immigration|\bopt\b)"
_OBTAINABLE = [
    # "ability to obtain", "obtain and maintain", "assist you in obtaining one".
    r"\b(?:obtain(?:ing)?|attain(?:ing)?|acquir(?:e|ing))\b" + _gap(60) + _CL,
    r"\b(?:obtain(?:ing)?|attain(?:ing)?|acquir(?:e|ing))\s+(?:one|it)\b",
    r"\bobtain\s+and\s+maintain\b",
    r"\bassist\w*\s+(?:you\s+)?(?:in\s+|with\s+)?obtaining\b",
    # Not Lockheed's footer "must meet eligibility requirements for access to classified ...".
    r"\beligib(?:le|ility)\b(?!\s+requirements?\b)"
    + _gap(40)
    + rf"(?:{_CL}|\bsc\b|\bdv\b|\bclassified\b)",
    r"\bwilling(?:ness)?\s+to\s+(?:obtain|undergo|apply\s+for|submit\s+to|go\s+through)\b",
    # Sponsoring a person (not relocation or a visa) or a clearance, unless it is ruled out.
    r"\bwe\s+(?:will|can|are\s+able\s+to)\s+sponsor\s+(?:you|candidates|applicants|eligible"
    r"|qualified|selected|new\s+hires|one|it|the\s+(?:right\s+|selected\s+)?candidate)\b"
    r"(?![^.;\n]{0,40}" + _IMMIGRATION + ")",
    r"(?<!not )(?<!unable to )(?<!cannot )(?<!not require )(?<!no )"
    r"\bsponsor(?:s|ship|ing|ed)?\b(?!\s+(?:is|are)\s+not\b)" + _gap(60) + _CL,
    r"(?<!no )(?<!no security )"
    + _CL
    + _gap(40)
    + r"\bsponsor(?:s|ship|ing|ed)?\b(?![^.;\n]{0,30}\b(?:not|unavailable)\b)",
    # Held clearance only preferred, or needed some time after start.
    _CL_NICE,
    _NICE_HELD,
    _CL + _gap(40) + r"\brequired\s+(?:after|within)\b",
]
_OBTAINABLE_RE = re.compile("|".join(_OBTAINABLE), re.I)

# Structured fields (General Dynamics, Northrop Grumman); the value may sit on the next line.
_FIELD_VALUE = r"\s*:[ \t]*\n?[ \t]*([^\n]*)"
_GD_POSSESS_RE = re.compile(r"clearance\s+level\s+must\s+currently\s+possess" + _FIELD_VALUE, re.I)
_GD_OBTAIN_RE = re.compile(
    r"clearance\s+level\s+must\s+be\s+able\s+to\s+obtain" + _FIELD_VALUE, re.I
)
_NG_START_RE = re.compile(r"clearance\s+required\s+for\s+start" + _FIELD_VALUE, re.I)
_NG_TYPE_RE = re.compile(r"clearance\s+type" + _FIELD_VALUE, re.I)
_NONE_VALUE_RE = re.compile(r"(?:none|n/?a|not\s+(?:required|applicable)|no)\b|$", re.I)
# A field value when the next label follows on the same line ("START: Yes CLEARANCE TYPE: ...").
_VALUE_START_RE = re.compile(
    r"(?:yes|no|none|n/?a|not\s+(?:required|applicable)|top\s+secret|secret|confidential|ts|sci"
    r"|interim)\b",
    re.I,
)


def _normalise(text: str) -> str:
    # "U.S." would otherwise end a sentence for the sentence-bounded patterns below.
    return re.sub(r"\bU\.S\.(?:A\.)?", "US", text or "")


def _field(pattern: re.Pattern[str], text: str) -> str | None:
    """A field's value, "" when it is empty, None when the field is absent."""
    m = pattern.search(text)
    if not m:
        return None
    value = m.group(1).strip()
    if ":" in value:  # flattened onto one line: keep a leading value, else the field is empty
        v = _VALUE_START_RE.match(value)
        return v.group(0) if v else ""
    return value


def _is_none(value: str) -> bool:
    return bool(_NONE_VALUE_RE.match(value))


def _structured_status(text: str) -> str | None:
    """Verdict from explicit requisition fields, which beat any prose."""
    possess = _field(_GD_POSSESS_RE, text)
    if possess is not None and not _is_none(possess):
        return "active"
    start = _field(_NG_START_RE, text)
    if start is not None and re.match(r"yes\b", start, re.I):
        return "active"
    if start is not None and re.match(r"no\b", start, re.I):
        kind = _field(_NG_TYPE_RE, text)
        return "none" if kind is not None and _is_none(kind) else "obtainable"
    if possess is not None:
        obtain = _field(_GD_OBTAIN_RE, text)
        return "obtainable" if obtain and not _is_none(obtain) else "none"
    return None


# Text just before an obtain/eligibility phrase that attaches it to the held clearance as an
# extra ("Active TS with eligibility and willingness to obtain SCI", "... and be able to obtain
# TS/SCI") rather than offering it instead.
_ABLE = r"(?:eligib(?:le|ility)|ab(?:le|ility)|willing(?:ness)?)"
_ADD_ON_RE = re.compile(
    r"\b(?:with|plus|and|along\s+with|as\s+well\s+as)\s+(?:(?:the|an?|your)\s+)?"
    rf"(?:(?:be\s+)?{_ABLE}\s+(?:(?:and|&)\s+{_ABLE}\s+)?(?:to\s+)?)?$",
    re.I,
)
_OR_RE = re.compile(r"\bor\b", re.I)
_HELD_CL_RE = re.compile(_HELD + _gap(50) + _CL, re.I)  # "Active Top Secret", no "required"
# A sentence/line that offers its obtain phrase instead of a held clearance required elsewhere.
_ALTERNATIVE_RE = re.compile(
    r"^\W*or\b|\balternatively\b|\botherwise\b|\binstead\b|\bin\s+lieu\b|\bwithout\b"
    r"|\balso\s+(?:be\s+)?(?:considered|welcome|encouraged)\b|\bnot\s+yet\b"
    r"|\b(?:do|does)\s*(?:not|n't)\s+(?:currently\s+|already\s+)?(?:hold|have|possess)\b",
    re.I,
)
_LEVEL_RE = re.compile(
    r"\btop\s+secret\b|\bts\b|\bsci\b|\bsecret\b|\bpoly(?:graph)?\b|\bhigher\b", re.I
)


def _relaxed(text: str) -> bool:
    """Whether obtainable language relaxes the requirement. An obtain phrase that follows a
    held clearance in the same sentence or line counts only as an alternative to it ("or ...
    obtain one"), not when it is added on top ("with ... willingness to obtain SCI"). One in
    another sentence/line than a required held clearance that names a level to obtain or prefer
    ("Must be able to obtain a Top Secret clearance") is an upgrade, so the requirement stands
    unless that sentence/line offers it as an alternative ("Alternatively, ...")."""
    units = _UNIT_SPLIT_RE.split(text)
    required = {i for i, unit in enumerate(units) if _ACTIVE_RE.search(unit)}
    for i, unit in enumerate(units):
        active = _ACTIVE_RE.search(unit)
        held = [x.start() for x in (active, _HELD_CL_RE.search(unit)) if x]
        for m in _OBTAINABLE_RE.finditer(unit):
            before = [x for x in held if x < m.start()]
            if before:
                between = unit[min(before) : m.start()]
                if _ADD_ON_RE.search(between) and not _OR_RE.search(between):
                    continue
                if active and active.start() < m.start():
                    return True  # an alternative to the requirement in this sentence/line
            if (
                required - {i}
                and _LEVEL_RE.search(unit, m.start())
                and not _ALTERNATIVE_RE.search(unit)
            ):
                continue  # an upgrade on top of a held clearance required elsewhere
            return True
    return False


# A preference for another clearance than the required one, in the same sentence or line ("Active
# Secret clearance required, TS/SCI preferred").
_PREFERENCE_RE = re.compile(rf"(?P<before>{_CL_NICE})|{_NICE_HELD}", re.I)
_NICE_RE = re.compile(_NICE, re.I)
_ANY_CL_RE = re.compile(rf"{_CLP}|{_LEVEL_RE.pattern}", re.I)
# Where the clause that holds a preference may start; a closed "(...)" is part of its clause, and
# so is a list of levels ("active Secret, Top Secret or TS/SCI clearance preferred").
_CLAUSE_RE = re.compile(
    r"(?<=clearance),|,(?!\s*(?:top\s+secret|secret|ts(?:\s*/\s*sci)?|sci),?\s+(?:or|and)\b)"
    r"|[;:\u2013\u2014]|\s-+\s|[(\[](?![^()\[\]]*[)\]])|\b(?:required|mandatory|a\s+must)\b",
    re.I,
)
_CLAUSE_WINDOW = 300  # how far before a preference its clause is looked for
_JOIN_RE = re.compile(r"\b(?:with|and|but|plus|while|though|although)\b", re.I)
# A new clause between "preferred" and a held clearance: "Python preferred, active TS required".
_NEW_CLAUSE_RE = re.compile(r"[,;)]|\b(?:and|but)\b", re.I)
_OBTAIN_RE = re.compile(r"\b(?:obtain|attain|acquir|eligib|sponsor|willing)", re.I)


def _preference_span(unit: str, m: re.Match[str]) -> tuple[int, int]:
    """The part of a sentence/line that a _PREFERENCE_RE match makes optional."""
    if not m["before"]:  # "Preferred: active TS/SCI"
        nice = _NICE_RE.match(unit, m.start())
        new = _NEW_CLAUSE_RE.search(unit, nice.end(), m.end()) if nice else None
        if nice and new and _ACTIVE_RE.search(re.split("[,;]", unit[new.end() :])[0]):
            return nice.span()  # it belongs to the words before it, not to this clearance
        return m.span()
    # The nearest clause start with a clearance after it: "(preferred)" is about the one before.
    end = m.end()
    nice_at = [n.start() for n in _NICE_RE.finditer(unit, m.start(), end)][-1]
    first = max(0, m.start() - _CLAUSE_WINDOW)
    starts = [c.end() for c in _CLAUSE_RE.finditer(unit, first, nice_at)]
    start = max((x for x in starts if _ANY_CL_RE.search(unit, x, nice_at)), default=first)
    # "Must have an active TS clearance with SCI preferred": only what is joined on is optional.
    for join in _JOIN_RE.finditer(unit, start, nice_at):
        if _ANY_CL_RE.search(unit, join.end(), nice_at) and _ACTIVE_RE.search(
            unit[start : join.start()]
        ):
            return join.start(), end
    return start, end


def _without_extras(unit: str) -> str:
    """A sentence/line without the clearances it only prefers, when it requires a held clearance
    apart from them. Unchanged when the held clearance itself is only preferred, or when a
    preference offers to obtain one instead ("or eligible for a Secret clearance preferred")."""
    kept = unit
    for m in reversed(list(_PREFERENCE_RE.finditer(unit))):
        start, end = _preference_span(unit, m)
        phrase = unit[start:end]
        if _OR_RE.search(phrase) and _OBTAIN_RE.search(phrase):
            return unit
        kept = kept[:start] + " " + kept[end:]
    return kept if _ACTIVE_RE.search(kept) else unit


def mentions_clearance(text: str) -> bool:
    """Whether the text says anything about a security clearance. When it does, a "none" from
    clearance_status() is an explicit "not required", not a lack of evidence."""
    return bool(_MENTION_RE.search(_normalise(text)))


def clearance_status(text: str) -> str:
    """Classify a description's security-clearance requirement.

    Returns "active" (must already hold one at start), "obtainable" (can be obtained, sponsored or
    is only preferred), "none" (not mentioned or explicitly not required) or "unclear" (mentioned
    without a decidable requirement; the caller may ask the LLM).
    """
    t = _normalise(text)
    structured = _structured_status(t)
    if structured:
        return structured
    if not _MENTION_RE.search(t):
        return "none"
    parts = re.split(f"({_UNIT_SPLIT_RE.pattern})", t)  # the separators at odd places
    t = "".join(part if i % 2 else _without_extras(part) for i, part in enumerate(parts))
    if _relaxed(t):
        return "obtainable"  # also when an active clearance is asked for: keep the job
    if _ACTIVE_RE.search(t):
        return "active"
    return "none" if _NOT_REQUIRED_RE.search(t) else "unclear"


_UNIT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\s*\n\s*")
_MENTION_WINDOW = 400  # a mentioning sentence/line longer than this is cut around the mention
_CONTEXT_WINDOW = 150  # a neighbour longer than this keeps only the end nearest the mention


def _clip_unit(unit: str, mentions: bool, before_mention: bool) -> str:
    """Cut an over-long sentence/line so one run-on line cannot crowd out the mentions."""
    if mentions:
        if len(unit) <= _MENTION_WINDOW:
            return unit
        m = _MENTION_RE.search(unit)
        start = max(0, m.start() - _MENTION_WINDOW // 3) if m else 0
        return unit[start : start + _MENTION_WINDOW].strip()
    if len(unit) <= _CONTEXT_WINDOW:
        return unit
    return unit[-_CONTEXT_WINDOW:].strip() if before_mention else unit[:_CONTEXT_WINDOW].strip()


def clearance_snippets(text: str, limit: int = 1500) -> str:
    """Sentences/lines that mention a clearance, each with its neighbours, for the LLM fallback.

    Neighbours keep field values that sit on the next line ("Must Currently Possess:\\nTop
    Secret/SCI"). Separate passages are joined with " ... "; the result is at most `limit` chars.
    """
    units = [u.strip() for u in _UNIT_SPLIT_RE.split(_normalise(text)) if u.strip()]
    mentions = {i for i, u in enumerate(units) if _MENTION_RE.search(u)}
    keep = sorted({j for i in mentions for j in (i - 1, i, i + 1)} & set(range(len(units))))
    passages: list[list[str]] = []
    for prev, i in zip([None, *keep], keep, strict=False):
        if prev is None or i != prev + 1:
            passages.append([])
        passages[-1].append(_clip_unit(units[i], i in mentions, i + 1 in mentions))
    out = " ... ".join(" ".join(p) for p in passages)
    if len(out) > limit:
        out = out[:limit].rsplit(" ", 1)[0] if " " in out[:limit] else out[:limit]
    return out
