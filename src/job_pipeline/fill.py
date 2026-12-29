"""`apply --fill`: type a ready packet into its hosted application form, in a visible browser,
and hand it over before Submit.

Only Greenhouse, Lever, Ashby and Workable forms, whose fields job-pipeline reads with their board
keys (the element ids or names on the hosted form). plan() decides, from the form and the
applicant profile, what goes into which field and what is left for the person: contact fields,
links, current location and company, the packet's resume and letter, its references in one box
that asks for them, and the work-authorization and relocation answers the profile states.
EEO, demographic and self-identification questions are never touched; legal and attestation
questions, essays and everything else are left. blocker() spots a CAPTCHA or bot check, a
sign-in or account step, or a verification code, which stop the fill: it never tries one.
run() does the typing with Playwright (the optional "fill" extra) in a dedicated browser
profile, one form per tab of one browser, then hands the browser over. Nothing here ever
clicks Submit, and while it fills, any form submission the page would make is blocked, also on a
page it goes on to.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import browser_proxy, forms
from .applicant import Applicant
from .location import spell_out_state

SUPPORTED = ("greenhouse", "lever", "ashby", "workable")

# Each board's standard contact inputs, by key: (label, what to type). A read form lists the
# ones it has, except Lever's, whose standard section form() leaves out. "link:a|b" is the
# profile's link a, else b. A "location" is typed into an autocomplete (a "place" step).
_STANDARD: dict[str, dict[str, tuple[str, str]]] = {
    "greenhouse": {
        "first_name": ("First name", "first_name"),
        "last_name": ("Last name", "last_name"),
        "preferred_name": ("Preferred name", "preferred_name"),
        "email": ("Email", "email"),
        "phone": ("Phone", "phone"),
    },
    "lever": {
        "name": ("Full name", "full_name"),
        "email": ("Email", "email"),
        "phone": ("Phone", "phone"),
        "urls[LinkedIn]": ("LinkedIn", "link:linkedin"),
        "urls[GitHub]": ("GitHub", "link:github"),
        "urls[Twitter]": ("Twitter", "link:twitter"),
        "urls[Portfolio]": ("Portfolio", "link:portfolio|website"),
        "location": ("Current location", "location"),
        "org": ("Current company", "current_company"),
    },
    "ashby": {
        "_systemfield_name": ("Name", "full_name"),
        "_systemfield_email": ("Email", "email"),
        "_systemfield_location": ("Location", "location"),
    },
    "workable": {
        "firstname": ("First name", "first_name"),
        "lastname": ("Last name", "last_name"),
        "email": ("Email", "email"),
        "phone": ("Phone", "phone"),
    },
}
_RESUME_KEY = {
    "greenhouse": "resume",
    "lever": "resume",
    "ashby": "_systemfield_resume",
    "workable": "resume",
}
_TEXT_KINDS = ("short", "long", "url", "other")

# Voluntary self-identification: never filled, never listed.
_EEO_RE = re.compile(
    r"\b(gender|sex|sexual orientation|race|racial|ethnic\w*|hispanic|latin[aox]|veteran\w*|"
    r"disabilit\w*|demographic\w*|self[- ]identif\w*|voluntary|eeo\w*|pronouns?|transgender|"
    r"lgbt\w*)\b"
)
# Legal and attestation questions: left for the person, whatever the profile says.
_LEGAL_RE = re.compile(
    r"\b(certif\w*|attest\w*|acknowledg\w*|agree\w*|consent\w*|privacy|terms|polic(?:y|ies)|"
    r"arbitrat\w*|true|accurate|convict\w*|criminal|felony|background (?:check|screening)|"
    r"non-?compete|non-?solicit\w*|signature|e-?sign\w*|initials|export control\w*|itar|"
    r"government official|conflict of interest|confirm\w*|withh[eo]ld\w*|declar\w*)\b"
)
# What a choice question is about, which says why one is left.
_AUTHORIZED_RE = re.compile(
    r"\b(?:authori[sz]\w*|(?:eligible|entitled|permitted|legally able|right) to work|work permit)\b"
)
_SPONSORSHIP_RE = re.compile(r"\bsponsor\w*")
_WITHOUT_SPONSORSHIP_RE = re.compile(r"\b(?:without|with no|no need)\b[^,;]*\bsponsor")
_RELOCATE_RE = re.compile(r"\brelocat\w*")

# The work-authorization, sponsorship and relocation questions the profile answers, each matched
# whole. A Yes or No is a statement on an application, and one more word can turn it around or
# ask something else ("temporary work authorization", "not authorized", "unable to relocate"), so
# a question with anything these don't know is left for the person. Add a wording here only when
# the profile's answer is right for it.
_JOB = (
    r"(?:this|the|that|our) (?:job|role|position|opportunity)"
    r"(?:(?: for which)? you are applying(?: for| to)?)?"
)
# The job's country, by name or description ("the country for which you are applying").
_COUNTRY = (
    r"(?:(?:the )?(?:u\.?s\.?(?:a\.?)?|united states(?: of america)?(?: \(usa?\))?|u\.?k\.?|"
    r"united kingdom(?: \(uk\))?|eu|european union|netherlands|philippines|czech republic|"
    r"united arab emirates|uae)|"
    r"argentina|australia|austria|belgium|brazil|bulgaria|canada|chile|china|colombia|costa rica|"
    r"croatia|cyprus|czechia|denmark|egypt|estonia|finland|france|germany|greece|hong kong|"
    r"hungary|india|indonesia|ireland|israel|italy|japan|kenya|latvia|lithuania|luxembourg|"
    r"malaysia|malta|mexico|new zealand|nigeria|norway|pakistan|peru|poland|portugal|romania|"
    r"saudi arabia|serbia|singapore|slovakia|slovenia|south africa|south korea|spain|sweden|"
    r"switzerland|taiwan|thailand|turkey|ukraine|vietnam|"
    r"(?:this|that) (?:country|location)|"
    r"the (?:country|location)(?:"
    rf" of {_JOB}|"
    r"(?: (?:in|for|to) which| where| that)? you (?:are applying|applied|(?:will|would) be working)"
    r"(?: for| to| in)?|"
    rf"(?: in which| where) {_JOB} is (?:located|based)))"
)
_IN = rf"(?: (?:here|there|(?:in|within) {_COUNTRY}))?"
_LEGALLY = r"(?:(?:legally|lawfully|currently|presently|now) )*"
_NOW = r"(?:now|currently|presently|today|at this time|at present)"
_LATER = r"(?:(?:at any (?:time|point) )?in (?:the )?future|at any (?:time|point)|later)"
_WHEN = rf"(?:(?:either )?{_NOW}(?:,? (?:or|and|and/or) {_LATER})?|{_LATER})"
_WORK = rf"to {_LEGALLY}work(?: legally| lawfully)?{_IN}"
_ARE_AUTHORIZED = (
    rf"(?:are you {_LEGALLY}(?:authori[sz]ed|eligible|entitled|permitted|(?<=legally )able)"
    rf" {_WORK}|"
    rf"do you {_LEGALLY}have (?:the )?(?:legal )?(?:right|authori[sz]ation|permission) {_WORK})"
)
_HAVE_PERMIT = (
    rf"do you {_LEGALLY}(?:have|hold|possess) (?:(?:an?|the|any|current|valid|required|necessary|"
    r"legal|proper|appropriate) )*work (?:authori[sz]ation|permit)"
    rf"(?: (?:in|for) {_COUNTRY})?"
)
_CAN_WORK = (
    rf"(?:can you {_LEGALLY}work(?: legally| lawfully)?{_IN}|"
    rf"(?:are you|will you be) {_LEGALLY}able {_WORK})"
)
_SPONSORSHIP = (
    r"(?:(?:any|an?|our|current or future|company|employer|visa|work|employment|immigration|"
    r"permit|authori[sz]ation|(?:form|type|kind) of) )*sponsorship"
    r"(?:"
    r" for (?:(?:an?|any|your|employment|employment-based|work|working|immigration) )*"
    r"(?:visa(?: status)?|work permit|work authori[sz]ation|immigration status)|"
    r" to (?:obtain|maintain|obtain or maintain) (?:your )?work authori[sz]ation|"
    rf" (?:in order )?(?:{_WORK}|to continue (?:to work|working){_IN})|"
    r" (?:from|by) (?:us|an employer|your employer|the company|our company)|"
    rf" for {_JOB}|"
    rf",? {_WHEN}|"
    r",? or will you in the future|"
    r" \((?:eg|for example|such as)[^()?]*\)"
    r")*"
)
_END = r"(?: \((?:required|yes/no|yes or no)\))?[ *:?.]*"
_IS_AUTHORIZED_RE = re.compile(
    rf"(?:{_ARE_AUTHORIZED}(?: {_NOW}| for {_JOB})?|{_HAVE_PERMIT}){_END}"
)
_NEEDS_SPONSORSHIP_RE = re.compile(
    rf"(?:if hired,? )?(?:do|will|would) you,?(?: {_WHEN},?)?"
    rf"(?: or (?:do|will|would) you,?(?: {_WHEN},?)?)? (?:need|require) {_SPONSORSHIP}{_END}"
)
# Authorized or able to work "without the need for sponsorship": one answer that both of the
# profile's decide.
_WORKS_WITHOUT_RE = re.compile(
    rf"(?:{_ARE_AUTHORIZED}|{_CAN_WORK}),? (?:without|with no)"
    r"(?: (?:the |any )?(?:need|requirement) (?:for|of)| requiring| needing)?"
    rf" {_SPONSORSHIP}{_END}"
)
# A place to move to: a few words, none of which starts a condition or a second question.
_MOVE_TO = (
    r" to(?: (?!(?:and|or|if|for|by|in|on|at|with|within|without|before|after|but|not|when|unless|"
    r"until|under|from|as|be|this|next|now|asap|\w+ly)\b)[\w.,'-]+){1,6}"
)
_WILLING_TO_MOVE_RE = re.compile(
    r"(?:(?:are you|(?:would|will) you be) (?:currently )?"
    r"(?:(?:willing|able|prepared|happy|open) to relocate|open to (?:relocating|relocation)|"
    r"interested in (?:relocating|relocation))|"
    r"(?:can|would|will) you relocate|would you consider (?:relocating|relocation))"
    rf"(?:{_MOVE_TO})?(?: for (?:{_JOB}|work))?(?: if (?:needed|necessary|required|hired))?{_END}"
)
# Asked about today only: someone who will need sponsorship later may not need it yet.
_NOW_RE = re.compile(rf"\b{_NOW}\b")
_LATER_RE = re.compile(r"\b(?:future|later|at any (?:time|point))\b")
# Beside the question, what may change its answer: how to answer it ("Select No if...").
_HOW_TO_ANSWER_RE = re.compile(
    r"\b(?:answer|select|choose|check|mark|say|pick)\b.*\b(?:if|unless|when|even)\b|"
    r"\b(?:if|unless|when|even)\b.*\b(?:answer|select|choose|check|mark|say|pick)\b"
)
_STATUS_RE = re.compile(r"\b(?:visas?|citizen\w*|opt|cpt|h-?1b|green card|resident\w*)\b")
_LINK_KINDS = (
    ("linkedin", re.compile(r"linked ?in")),
    ("github", re.compile(r"git ?hub")),
    ("twitter", re.compile(r"twitter|\bx\.com\b|\bx profile\b")),
    ("portfolio", re.compile(r"portfolio")),
    ("website", re.compile(r"web ?site|personal site|home ?page|blog")),
)
_OTHER_LINK = {"portfolio": "website", "website": "portfolio"}
# What a request for the applicant's own link is made of. A link question with any other word may
# want someone else's ("current employer website") or one particular page ("GitHub project you
# admire"), so it is left for the person. Add a word here only when it can't make it so.
_OWN_LINK_RE = re.compile(
    r"\b(?:"
    r"linkedin\.com(?:/in\b[^\s)]*)?|(?:github|twitter|x)\.com|https?|www|"
    # the sites, and what a link is called
    r"linked ?in|git ?hub|git ?lab|bitbucket|twitter|x|behance|dribbble|kaggle|medium|xing|"
    r"instagram|facebook|youtube|stack ?overflow|(?:google )?scholar|social(?: media)?|networks?|"
    r"(?:web ?)?(?:sites?|pages?)|home ?pages?|blogs?|portfolios?|profile?s?|perfil|profilo|"
    r"profiel|ur[li]s?|(?:hyper)?links?|(?:web )?address(?:es)?|handles?|user ?names?|user id|"
    r"accounts?|online presence|"
    # what else the same box takes
    r"resume|cv|repos?|repositor(?:y|ies)|projects|open[- ]source|contributions|"
    r"(?:work|code|writing|design) samples?|samples?(?: of (?:your )?work)?|of (?:your )?work|"
    # whose and which
    r"(?:your|my|the)(?: own)?|(?:candidate|applicant)(?:['\u2019]?s)?|an?|any|other|additional|"
    r"relevant|personal|professional|public|online|current|full|complete|direct|valid|"
    r"design|designer|ux|ui|creative|art|writing|developer|"
    # how it is asked for
    r"what(?: is|['\u2019]s)|where (?:can|do|should) (?:we|i)|(?:can|could|do|if) you|have|find|"
    r"see|view|(?:show|share with|give|send) us|you on|please|kindly|share|provide|enter|include|"
    r"add|list|insert|paste|submit|here|below|to|for|and|or|etc|one|pdf|e\.?g|"
    r"if (?:any|available|applicable|none|not applicable)|n/a|optional|required|preferred|"
    r"recommended"
    r")\b"
)
# In the guidance after a link question, whose link it asks for when not the applicant's.
_SOMEONE_ELSE_RE = re.compile(
    r"\b(?:employers?|references?|referees?|referrers?|managers?|supervisors?|co-?workers?|"
    r"colleagues?|friends?|mentors?|someone|your (?:\w+ )?(?:company|business|organi[sz]ation)|"
    r"compan(?:y|ies)(?: you|['\u2019]s)|admired?)\b"
)
_PHONE_RE = re.compile(r"(mobile |cell |primary )?(phone|telephone|mobile|cell)( phone)?( number)?")
_PREFERRED_RE = re.compile(r"preferred (first )?name\b")
# Where the person lives now (never where they'd like to work, or would move to).
_LOCATION_RE = re.compile(
    r"((your|current|present) )?(location|city)( \(city\))?|city(,| and) state|"
    r"where (are you|do you) (currently |now )?(located|based|live|reside)( now| currently)?|"
    r"(what is )?(the|your) address (from which|where) you (plan|intend|will|would)\b.*"
)
_COMPANY_RE = re.compile(r"(current|present) (company|employer)( name)?")
_PLAIN_KINDS = ("short", "long", "other")

LEGAL = "legal or attestation question: yours to answer"
NOT_STATED = "not in your profile"
YOURS = "yours to answer"
NOT_YOUR_LINK = f"may not ask for your own link: {YOURS}"


@dataclass(frozen=True)
class Step:
    key: str  # the board's field key: the element's id, name or data-ui on the form
    label: str
    action: str  # "text" | "place" (typed into an autocomplete) | "file" | "choice"
    value: str  # the text, the file's path, or the option to pick ("Yes"/"No")


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    left: list[tuple[str, str]] = field(default_factory=list)  # (label, why), required ones


def _link(person: Applicant, kinds: str) -> str:
    return next((person.links[k] for k in kinds.split("|") if person.links.get(k)), "")


def _value(person: Applicant, what: str) -> str:
    if what.startswith("link:"):
        return _link(person, what.removeprefix("link:"))
    return str(getattr(person, what) or "")


def _action(what: str) -> str:
    return "place" if what == "location" else "text"


def _link_kinds(question: str) -> str:
    """The profile links a link question asks for, "" when it names none."""
    for kind, pattern in _LINK_KINDS:
        if pattern.search(question):
            return f"{kind}|{_OTHER_LINK[kind]}" if kind in _OTHER_LINK else kind
    return ""


def _own_link(label: str) -> bool:
    """A link question that plainly asks for the applicant's own link."""
    unknown = re.search(r"\w", _OWN_LINK_RE.sub(" ", forms.question(label)))
    return not unknown and not _SOMEONE_ELSE_RE.search(" ".join(forms.sentences(label)))


def _why_left(text: str) -> str:
    """Why a choice question _answer() doesn't read is the person's, by what text mentions."""
    authorized = bool(_AUTHORIZED_RE.search(text))
    sponsorship = bool(_SPONSORSHIP_RE.search(text))
    if _RELOCATE_RE.search(text):
        if authorized or sponsorship:
            return f"two questions in one (relocation and work authorization): {YOURS}"
        return f"not simply whether you'd relocate: {YOURS}"
    if _WITHOUT_SPONSORSHIP_RE.search(text):
        return f"working without sponsorship: {YOURS}"
    if authorized and sponsorship:
        return f"two questions in one (authorization and sponsorship): {YOURS}"
    if authorized:
        return f"not simply whether you're authorized to work: {YOURS}"
    if sponsorship:
        return f"not simply whether you need sponsorship: {YOURS}"
    return YOURS


def _plain_question(label: str) -> str:
    """The one sentence of label that is a question the profile answers, "" when there is none
    or when the rest of label asks another or may change its answer."""
    parts = forms.sentences(label)
    shapes = (_IS_AUTHORIZED_RE, _NEEDS_SPONSORSHIP_RE, _WORKS_WITHOUT_RE, _WILLING_TO_MOVE_RE)
    at = next((i for i, s in enumerate(parts) if any(r.fullmatch(s) for r in shapes)), None)
    if at is None:
        return ""
    before, after = parts[:at], parts[at + 1 :]
    if any("?" in s or _HOW_TO_ANSWER_RE.search(s) for s in before + after):
        return ""
    changes = (_AUTHORIZED_RE, _SPONSORSHIP_RE, _RELOCATE_RE, _STATUS_RE, _LEGAL_RE)
    if any(r.search(s) for s in after for r in changes):
        return ""
    return parts[at]


def _answer(label: str, person: Applicant) -> tuple[str, str]:
    """A choice question's (option, why left): the work-authorization, sponsorship or
    willing-to-relocate answer the profile states, for a question that asks just that, or
    ("", why) for anything else. Authorized or able to work "without the need for sponsorship"
    is Yes only when the person is authorized and won't need sponsorship."""
    question = _plain_question(label)
    if not question:
        return "", _why_left(" ".join(forms.sentences(label)))
    if _WILLING_TO_MOVE_RE.fullmatch(question):
        if person.relocate is None:
            return "", f"relocation: {NOT_STATED}"
        return ("Yes" if person.relocate else "No"), ""
    if _IS_AUTHORIZED_RE.fullmatch(question):
        stated = person.authorized
    else:
        stated = person.sponsorship
        without = bool(_WORKS_WITHOUT_RE.fullmatch(question))
        if without and None in (person.authorized, person.sponsorship):
            return "", f"work authorization: {NOT_STATED}"
        now_only = _NOW_RE.search(question) and not _LATER_RE.search(question)
        if now_only and person.sponsorship and not (without and not person.authorized):
            return "", f"whether you need sponsorship already: {YOURS}"
        if without:
            stated = person.authorized and not person.sponsorship
    if stated is None:
        return "", f"work authorization: {NOT_STATED}"
    return ("Yes" if stated else "No"), ""


def _step(
    f: forms.Field,
    person: Applicant,
    resume: Path,
    letter: Path | None,
    references: str = "",
    references_doc: Path | None = None,
) -> Step | str:
    """What to do with one of the form's own fields: a Step, or why it is left ("" when it
    is left without a word, as voluntary questions are)."""
    q = forms.question(f.label)
    if _EEO_RE.search(q) or _EEO_RE.search(f.key.replace("_", " ").lower()):
        return ""
    if _LEGAL_RE.search(q):
        return LEGAL
    if forms.asks_references(f) and not forms.is_link(q):
        if references and f.kind == "long":
            return Step(f.key, f.label, "text", references)
        if references_doc and f.kind == "file":
            return Step(f.key, f.label, "file", str(references_doc))
        return "yours to fill in, from references.md" if references else YOURS
    if f.kind == "file":
        doc = forms.document(f)
        if doc == "Resume":
            return Step(f.key, f.label, "file", str(resume))
        if doc == "Cover Letter":
            return (
                Step(f.key, f.label, "file", str(letter))
                if letter
                else "no cover letter in the packet"
            )
        return "yours to upload"
    if f.kind == "choice":
        option, why = _answer(f.label, person)
        return Step(f.key, f.label, "choice", option) if option else why
    if f.kind in _TEXT_KINDS and forms.is_link(q) and (kinds := _link_kinds(q)):
        if not _own_link(f.label):
            return NOT_YOUR_LINK
        value = _link(person, kinds)
        return Step(f.key, f.label, "text", value) if value else NOT_STATED
    if f.kind in ("short", "other") and _PHONE_RE.fullmatch(q.rstrip(" *:")):
        return Step(f.key, f.label, "text", person.phone) if person.phone else NOT_STATED
    if f.kind == "short" and _PREFERRED_RE.match(q):
        name = person.preferred_name
        return Step(f.key, f.label, "text", name) if name else NOT_STATED
    if f.kind in _PLAIN_KINDS and _LOCATION_RE.fullmatch(q.rstrip(" *:?")):
        place = person.location
        return Step(f.key, f.label, "place", place) if place else NOT_STATED
    if f.kind in _PLAIN_KINDS and _COMPANY_RE.fullmatch(q.rstrip(" *:?")):
        company = person.current_company
        return Step(f.key, f.label, "text", company) if company else NOT_STATED
    return YOURS


def plan(
    board: str,
    fields: list[forms.Field] | None,
    person: Applicant,
    resume: Path,
    letter: Path | None,
    references: str = "",
    references_doc: Path | None = None,
) -> Plan:
    """What to fill on board's form (fields, None when it couldn't be read) from person's
    profile and the packet's resume, letter and references (references.paste_text, and as a
    document for a file field), and the required questions left for them."""
    standard = _STANDARD[board]
    out = Plan()
    seen: set[str] = set()

    def add(step: Step) -> None:
        if step.key not in seen:
            seen.add(step.key)
            out.steps.append(step)

    if fields is None or board == "lever":  # the standard fields the form doesn't list
        for key, (label, what) in standard.items():
            if value := _value(person, what):
                add(Step(key, label, _action(what), value))
        if fields is None:
            add(Step(_RESUME_KEY[board], "Resume", "file", str(resume)))
    for f in fields or []:
        if f.key in seen:
            continue
        if f.key in standard:
            got: Step | str = NOT_STATED
            what = standard[f.key][1]
            if value := _value(person, what):
                got = Step(f.key, f.label, _action(what), value)
        else:
            got = _step(f, person, resume, letter, references, references_doc)
        if isinstance(got, Step):
            add(got)
        elif got and f.required:
            out.left.append((f.label, got))
    return out


# --- What stops the fill --------------------------------------------------------------------

_CAPTCHA_RE = re.compile(
    r"captcha|challenges\.cloudflare\.com|turnstile|arkoselabs|funcaptcha", re.IGNORECASE
)
_BOT_CHECK_TITLE_RE = re.compile(r"^\s*(just a moment|attention required)", re.IGNORECASE)
_BOT_CHECK_RE = re.compile(
    r"verify (that )?you are (a )?human|are you a robot|"
    r"checking (if the site connection is secure|your browser)",
    re.IGNORECASE,
)
_SIGN_IN_RE = re.compile(
    r"\b(sign|log) ?in to (apply|continue)\b|\bcreate (an|your) account\b", re.IGNORECASE
)
_CODE_RE = re.compile(
    r"\b(verification|security|confirmation|one[- ]time|access) code\b|"
    r"\bcode (we|we've|we have|that was|that we) (just )?sent\b",
    re.IGNORECASE,
)


def blocker(page: dict) -> str | None:
    """What on the page needs the person, from a snapshot of it (see _SNAPSHOT): a visible
    CAPTCHA, a bot check, a sign-in or account step, or a verification code. None when the
    form is clear to fill. The invisible reCAPTCHA and hCaptcha most boards load don't count."""
    for frame in page.get("frames") or []:
        if _CAPTCHA_RE.search(frame) and "size=invisible" not in frame:
            return "a CAPTCHA (a bot check for you to complete)"
    text = str(page.get("text") or "")
    if _BOT_CHECK_TITLE_RE.search(str(page.get("title") or "")) or _BOT_CHECK_RE.search(text):
        return "a bot check for you to complete"
    if page.get("passwords") or _SIGN_IN_RE.search(text):
        return "a sign-in or account step"
    if page.get("codes") or _CODE_RE.search(text):
        return "a verification code"
    return None


def option_matches(text: str, answer: str) -> bool:
    """An option for answer ("Yes"): the word itself, or it opening a longer option ("Yes, I
    am authorized"), never another word that starts with it ("Yesterday")."""
    t, a = " ".join(str(text).split()).lower(), answer.lower()
    return t == a or (t.startswith(a) and not t[len(a)].isalnum())


def place_option(options: list[str], place: str) -> int | None:
    """Which location suggestion to pick for place: the first that starts with it, its
    two-letter US state as given or written out ("Burlington, VT" also takes "Burlington,
    Vermont, United States"). None when none does: a suggestion that shares only the city may be
    another state's."""
    spellings = {place, spell_out_state(place)}
    return next(
        (i for i, text in enumerate(options) if any(option_matches(text, s) for s in spellings)),
        None,
    )


# --- The browser ----------------------------------------------------------------------------


class FillError(Exception):
    """A browser fill that can't start: no Playwright, or no browser it can open."""


@dataclass
class Result:
    filled: list[Step] = field(default_factory=list)
    missing: list[Step] = field(default_factory=list)  # not on the page, or wouldn't take it
    stopped: str | None = None  # the blocker that stopped the fill, None when it ran through
    loaded: bool = True  # False when the form's page didn't load (stopped says why)
    closed: bool = False  # its tab or the browser was closed: there is no form to hand over


_CHANNELS = {"chrome": "chrome", "msedge": "msedge", "edge": "msedge", "chromium": None}
_DEFAULT_CHANNELS = ("chrome", "msedge", "chromium")
_INSTALL = "uv sync --extra fill` (or `pip install 'job-pipeline[fill]'`"
_NAVIGATE_MS = 60_000
_FORM_MS = 20_000  # Ashby and Workable draw their forms with JavaScript after the page loads
_ACTION_MS = 5_000
_OPTIONS_MS = 3_000
_POLL_MS = 250
_SETTLE_MS = 5_000  # a server-drawn form is typed into only once its scripts run
_SUBMIT_WORDS_RE = re.compile(r"submit|apply|send", re.IGNORECASE)

# What blocker() reads: the page's title and text, the visible iframes (a challenge shows in
# one), and visible password and one-time-code inputs.
_SNAPSHOT = """() => {
  const shown = el => {
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 20 || r.bottom <= 0 || r.right <= 0) return false;
    for (let n = el; n; n = n.parentElement) {
      const s = getComputedStyle(n);
      if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) {
        return false;
      }
    }
    return true;
  };
  const all = sel => [...document.querySelectorAll(sel)].filter(shown);
  return {
    title: document.title,
    text: ((document.body && document.body.innerText) || '').slice(0, 50000),
    frames: all('iframe').map(f => `${f.src} ${f.title || ''}`),
    passwords: all('input[type=password]').length,
    codes: all('input[autocomplete="one-time-code"]').length,
  };
}"""
# document.open(), and a write to a page that has loaded, take every listener off the document's
# window but keep the window. This has them call relisten(document) to put those back, before
# anything is written.
_ON_REWRITE = """relisten => {
  const { open, write } = Document.prototype;
  Document.prototype.open = function (...args) {
    const opened = open.apply(this, args);
    relisten(this);
    return opened;
  };
  for (const name of ['write', 'writeln']) {
    const native = Document.prototype[name];
    Document.prototype[name] = function (...args) {
      // writing nothing opens a loaded document, so relisten is done before the page's scripts run
      write.call(this);
      relisten(this);
      return native.apply(this, args);
    };
  }
}"""
# The block on submitting: --agent-fill's (Shared.no_submit), in every document of the browser from
# before its own scripts run, and --fill's (_GUARD). A form's submit event is stopped before the
# page hears it, so a script that sends from it doesn't either; form.submit() makes no such event,
# and nor does the window hear one from inside a shadow root (where web components draw their
# forms). Navigation events catch any other form a page posts. A page that sends from a script of
# its own, with no form submitted, looks no different from one saving or uploading, so there it is
# the press on a button that is stopped, when its name is plainly a final submit (FINAL). Every
# event of the press is, as a page may act on any of them; docs/APPLY.md lists the names. A page
# that rewrites itself gets its window's listeners back (_ON_REWRITE); the rest of the block
# outlives that.
_BLOCKED = "__jobPipelineBlocked"  # what _NO_SUBMIT calls to tell this process of a stopped try
_NO_SUBMIT = (
    r"""(_, on) => {
  const key = Symbol.for('jobPipelineNoSubmit');
  if (window[key]) { window[key].on = on; return; }
  const state = { on };
  Object.defineProperty(window, key, { value: state });
  // the page may have taken the name away
  const tell = () => { try { window.__jobPipelineBlocked(); } catch {} };
  const stop = e => {
    if (!state.on) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    tell();
  };
  const FINAL = new RegExp('^(submit( now)?'
    + '|(submit|send)( (my|your|the|this))?( job)? application( now)?)$');
  const BUTTON = 'button, [role~=button i], input:is([type=submit], [type=button], [type=image])';
  const shown = n => {  // the text n shows, a component's own and what is slotted into it
    if (n.nodeType === 3) return n.data;
    if (n.nodeType !== 1 || n.matches('script, style, svg, [aria-hidden=true i]')) return '';
    const { display, visibility } = getComputedStyle(n);
    if (display === 'none' || visibility === 'hidden') return '';
    if (n.matches('img')) return ` ${n.alt} `;
    const slotted = n.matches('slot') ? n.assignedNodes({ flatten: true }) : [];
    const inside = slotted.length ? slotted : [...(n.shadowRoot || n).childNodes];
    const text = inside.map(shown).join('');
    return display === 'inline' && !n.matches('br') || display === 'contents' ? text : ` ${text} `;
  };
  const names = b => {
    const ids = (b.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    const labels = ids.map(id => b.getRootNode().getElementById?.(id)?.textContent || '');
    const input = b.matches('input');
    const own = !input ? shown(b)
      : b.type === 'image' ? b.alt || 'Submit'
      : b.hasAttribute('value') ? b.value : b.type === 'submit' ? 'Submit' : '';
    const all = [labels.join(' '), b.getAttribute('aria-label') || '', own];
    return all.some(name => name.trim()) ? all : [b.title];
  };
  const final = b => names(b).some(
    name => FINAL.test(name.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim()));
  const press = e => {
    if (!state.on || (e.type.startsWith('key') && e.key !== 'Enter' && e.key !== ' ')) return;
    if (!e.composedPath().some(n => n.nodeType === 1 && n.matches(BUTTON) && final(n))) return;
    e.stopImmediatePropagation();
    // these two do what the button does, and each press has one of them
    if (e.type !== 'click' && e.type !== 'keydown') return;
    e.preventDefault();
    if (!e.repeat) tell();
  };
  const PRESSES = ['pointerdown', 'mousedown', 'touchstart', 'pointerup', 'mouseup', 'touchend',
    'click', 'dblclick', 'keydown', 'keypress', 'keyup'];
  const watch = root => {
    root.addEventListener('submit', stop, true);
    for (const type of PRESSES) root.addEventListener(type, press, true);
  };
  // a shadow root written in the page's HTML, before anything in it can be pressed
  const shadows = e => {
    for (const n of e.composedPath()) if (n instanceof ShadowRoot) watch(n);
  };
  state.listen = () => {  // adds nothing that is still there, so a try is told of once
    watch(window);
    for (const type of ['click', 'keydown']) window.addEventListener(type, shadows, true);
  };
  state.listen();
  // the document may be a frame's, whose window has a block of its own
  ("""
    + _ON_REWRITE
    + r""")(doc => { try { doc.defaultView[key].listen(); } catch {} });
  const attach = Element.prototype.attachShadow;
  Element.prototype.attachShadow = function (...args) {
    const root = attach.apply(this, args);
    watch(root);
    return root;
  };
  // the same root, or a closed one, when a script outside it sends its form
  for (const [proto, name] of [
    [HTMLFormElement.prototype, 'requestSubmit'], [HTMLElement.prototype, 'click'],
  ]) {
    const native = proto[name];
    proto[name] = function (...args) {
      const root = this instanceof Node && this.getRootNode();
      if (root instanceof ShadowRoot) watch(root);
      return native.apply(this, args);
    };
  }
  const submit = HTMLFormElement.prototype.submit;
  HTMLFormElement.prototype.submit = function () {
    if (state.on) tell();
    else submit.call(this);
  };
  if (window.navigation)
    window.navigation.addEventListener('navigate', e => {
      if (state.on && e.formData && e.cancelable) { e.preventDefault(); tell(); }
    });
}"""
)
# The same block for --fill (_guarded), whose yes/no buttons may be of type submit: the person
# submits, once they have the browser. It goes on the page being filled, once nothing on it needs
# the person, and with _GUARD_NEXT on any page that one goes on to; not on the frames in them.
_GUARD = f"on => ({_NO_SUBMIT})(null, on)"
_GUARD_NEXT = f"if (window === window.top) ({_GUARD})(true)"
_LISTEN_MS = 100
_FRAME_MS = 5_000  # for one frame of an open page to take the block, or drop it
_LABEL = """e => ((e.labels && e.labels[0] && e.labels[0].innerText)
  || (e.closest('label') && e.closest('label').innerText)
  || e.value || e.getAttribute('aria-label') || '').trim()"""
# The yes/no buttons next to a field (Ashby's Boolean questions), marked for a click. None once the
# part of the form around them holds another question too: another field, or, when the field's own
# part has its question's text (or it has a label), any text beside that and the buttons.
_NEAR_BUTTONS = r"""e => {
  const BUTTON = 'button, [role=button], [role=radio]';
  const own = [e, ...(e.labels || [])];
  const mine = x => own.some(o => o.contains(x));
  const text = (n, but) => {
    const walk = document.createTreeWalker(n, NodeFilter.SHOW_TEXT);
    while (walk.nextNode()) {
      const t = walk.currentNode;
      if (/[\p{L}\p{N}]/u.test(t.data) && !but(t)
          && !t.parentElement.closest(`${BUTTON}, script, style, noscript`)) return true;
    }
    return false;
  };
  let part = e, asked = own.length > 1;
  // from e itself, which may be the group that holds them
  for (let n = e, depth = 0; n && depth < 5; n = n.parentElement, depth++) {
    const others = [...n.querySelectorAll('input, select, textarea')].filter(
      f => !mine(f) && !(e.name && f.name === e.name) && !f.closest(BUTTON));
    if (others.length) return [];
    const buttons = [...n.querySelectorAll(BUTTON)];
    if (buttons.length >= 2) {
      if (asked && text(n, t => part.contains(t) || mine(t))) return [];
      buttons.forEach((b, i) => b.setAttribute('data-job-pipeline-option', String(i)));
      return buttons.map(b => (b.innerText || b.getAttribute('aria-label') || '').trim());
    }
    if (n.matches('fieldset, form, [data-field-path]')) return [];
    part = n;
    asked = asked || text(n, () => false);
  }
  return [];
}"""
# A location box's suggestions: listbox options (Ashby's), or Lever's own location dropdown rows,
# both checked on live forms (2026-12-21). Lever's box says it is one only by its class.
_SUGGESTIONS = "[role=option]:visible, .dropdown-location:visible"
_AUTOCOMPLETE = """e => e.getAttribute('role') === 'combobox'
  || e.hasAttribute('aria-autocomplete') || e.hasAttribute('list')
  || e.classList.contains('location-input')"""
_UNMARK = """() => document.querySelectorAll('[data-job-pipeline-option]')
  .forEach(b => b.removeAttribute('data-job-pipeline-option'))"""


def profile_dir(root: Path, environ: Mapping[str, str] | None = None) -> Path:
    """The browser profile --fill uses (its cookies and sign-ins, nothing else's):
    JOB_PIPELINE_BROWSER_PROFILE (relative to the project unless absolute), else browser-profile/
    in the project."""
    env = os.environ if environ is None else environ
    value = (env.get("JOB_PIPELINE_BROWSER_PROFILE") or "").strip()
    return root / Path(value).expanduser() if value else root / "browser-profile"


def check() -> None:
    """FillError unless Playwright is installed."""
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        raise FillError(f"--fill needs Playwright: run `{_INSTALL}`") from None


def _css(value: str) -> str:
    """value as a quoted CSS string, for an attribute selector."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _find(page: Any, key: str, kind: str = "") -> Any | None:
    """The element a board key names: by id, then name, then data-ui (Workable's uploads)."""
    q = _css(key)
    for attr in ("id", "name", "data-ui"):
        found = page.locator(f"{kind}[{attr}={q}]")
        if found.count():
            return found.first
    return None


def _text_box(page: Any, key: str) -> Any | None:
    """The text input or textarea a board key names, or the first one inside it. Ashby's
    location box has no id or name: only the entry around it names the field."""
    el = _find(page, key)
    if el is None:
        entry = page.locator(f"[data-field-path={_css(key)}]")
        if not entry.count():
            return None
        el = entry.first
    if el.evaluate("e => e.tagName") not in ("INPUT", "TEXTAREA"):
        inner = el.locator("input:not([type=hidden]):not([type=file]), textarea")
        return inner.first if inner.count() else None
    return el


def _type(page: Any, key: str, value: str) -> bool:
    el = _text_box(page, key)
    if el is None:
        return False
    el.fill(value, timeout=_ACTION_MS)
    return True


def _place(page: Any, key: str, place: str) -> bool:
    """Type place into a location field. When suggestions show (an autocomplete), pick the
    first that starts with it (place_option); False, the field cleared, when none does, or when an
    autocomplete shows none. A plain text box keeps the typed text."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    el = _text_box(page, key)
    if el is None:
        return False
    el.click(timeout=_ACTION_MS)
    el.fill(place, timeout=_ACTION_MS)
    el.press("End", timeout=_ACTION_MS)  # Lever searches on a key press, which fill() isn't
    options = page.locator(_SUGGESTIONS)
    try:
        options.first.wait_for(state="visible", timeout=_OPTIONS_MS)
    except PlaywrightTimeout:
        if not el.evaluate(_AUTOCOMPLETE):
            return True
        el.fill("")
        return False
    texts = options.all_inner_texts()
    pick = place_option(texts, place)
    if pick is None:
        el.fill("")
        el.press("Escape")
        return False
    options.nth(pick).click(timeout=_ACTION_MS)
    return True


def _upload(page: Any, key: str, path: str) -> bool:
    el = _find(page, key, "input[type=file]")
    if el is None:
        return False
    el.set_input_files(path, timeout=_ACTION_MS)
    return True


def _choose(page: Any, key: str, answer: str) -> bool:
    """Pick answer in a choice question, whichever way the board draws it: a select, radio
    buttons, a combobox, or yes/no buttons beside a hidden input. False when none of them
    offers exactly one option for it."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    q = _css(key)
    select = page.locator(f"select[id={q}], select[name={q}]")
    if select.count():
        labels = select.first.evaluate("e => [...e.options].map(o => o.label)")
        picks = [label for label in labels if option_matches(label, answer)]
        if len(picks) != 1:
            return False
        select.first.select_option(label=picks[0], timeout=_ACTION_MS)
        return True
    radios = page.locator(f"input[type=radio][name={q}]")
    if radios.count():
        texts = [radios.nth(i).evaluate(_LABEL) for i in range(radios.count())]
        picks = [i for i, text in enumerate(texts) if option_matches(text, answer)]
        if len(picks) != 1:
            return False
        radio = radios.nth(picks[0])
        try:
            radio.check(timeout=_ACTION_MS)
        except Exception:  # noqa: BLE001 - a radio drawn over: click it as the page would
            radio.evaluate("e => e.click()")
        return radio.is_checked()
    combo = page.locator(f"[id={q}][role=combobox], [name={q}][role=combobox]")
    if combo.count():
        box = combo.first
        box.click(timeout=_ACTION_MS)
        box.fill(answer, timeout=_ACTION_MS)
        options = page.locator("[role=option]:visible")
        for key in ("", "ArrowDown"):  # a menu that didn't open on the click opens on ArrowDown
            if key:
                box.press(key)
            try:
                options.first.wait_for(state="visible", timeout=_OPTIONS_MS)
                break
            except PlaywrightTimeout:
                continue
        else:
            box.fill("")
            box.press("Escape")
            return False
        texts = options.all_inner_texts()
        picks = [i for i, text in enumerate(texts) if option_matches(text, answer)]
        if len(picks) != 1:
            box.fill("")
            box.press("Escape")
            return False
        options.nth(picks[0]).click(timeout=_ACTION_MS)
        return True
    el = _find(page, key)
    if el is None:
        return False
    try:
        texts = el.evaluate(_NEAR_BUTTONS)
        picks = [
            i
            for i, text in enumerate(texts)
            if option_matches(text, answer) and not _SUBMIT_WORDS_RE.search(text)
        ]
        if len(picks) != 1:
            return False
        page.locator(f'[data-job-pipeline-option="{picks[0]}"]').click(timeout=_ACTION_MS)
        return True
    finally:
        page.evaluate(_UNMARK)


def _do(page: Any, step: Step) -> bool:
    if step.action == "file":
        return _upload(page, step.key, step.value)
    if step.action == "choice":
        return _choose(page, step.key, step.value)
    if step.action == "place":
        return _place(page, step.key, step.value)
    return _type(page, step.key, step.value)


_NAVIGATED = "a different page than the form (it navigated away)"
_TAB_CLOSED = "the tab was closed"


def _is_closed(page: Any, e: Exception) -> bool:
    """Whether e, raised by a call on page, came of the person closing its tab or the browser.
    The error can arrive before the page is marked closed, so its message counts too."""
    return page.is_closed() or "has been closed" in str(e)


def _blocked(page: Any) -> str | None:
    try:
        return blocker(page.evaluate(_SNAPSHOT))
    except Exception as e:  # noqa: BLE001 - e.g. the page navigated away mid-read
        return _TAB_CLOSED if _is_closed(page, e) else _NAVIGATED


def _wait_for_form(page: Any, plan: Plan) -> None:
    """Wait until one of the planned fields is on the page, or something blocks it; a page
    that shows neither in time, or can't be read, is left for the caller to look at."""
    selector = ", ".join(
        f"[{attr}={_css(s.key)}]" for s in plan.steps[:5] for attr in ("id", "name", "data-ui")
    )
    deadline = time.monotonic() + _FORM_MS / 1000
    while time.monotonic() < deadline:
        try:
            if (selector and page.locator(selector).count()) or _blocked(page):
                return
            page.wait_for_timeout(_POLL_MS)
        except Exception:  # noqa: BLE001 - its tab was closed, or it navigated away
            return


def _settle(page: Any) -> None:
    """Let the page load and its scripts take over the form, so nothing typed is lost when
    they do; a page that never goes quiet is filled anyway once the wait is up."""
    for state, timeout in (("load", _NAVIGATE_MS), ("networkidle", _SETTLE_MS)):
        try:
            page.wait_for_load_state(state, timeout=timeout)
        except Exception:  # noqa: BLE001 - a timeout: go on
            pass


def _launch(
    p: Any,
    profile: Path,
    channel: str | None,
    headless: bool,
    args: Sequence[str] = (),
    proxy: str | None = None,
) -> Any:
    """A persistent browser context in profile: channel if given (chrome, msedge, chromium),
    else the first of Chrome, Edge and Playwright's own Chromium that starts. args are extra
    browser switches, and proxy the browser_proxy every request goes through."""
    names = [channel.lower()] if channel else list(_DEFAULT_CHANNELS)
    unknown = [n for n in names if n not in _CHANNELS]
    if unknown:
        raise FillError(
            f"JOB_PIPELINE_BROWSER must be chrome, msedge or chromium, not {unknown[0]}"
        )
    profile.mkdir(parents=True, exist_ok=True)
    problems = []
    for name in names:
        try:
            return p.chromium.launch_persistent_context(
                str(profile),
                channel=_CHANNELS[name],
                headless=headless,
                no_viewport=not headless,
                accept_downloads=False,
                args=list(args),
                proxy={"server": proxy, "bypass": browser_proxy.BYPASS} if proxy else None,
            )
        except Exception as e:  # noqa: BLE001 - try the next browser
            problems.append(f"{name}: {_first_line(e)}")
    raise FillError(
        "couldn't start a browser (" + "; ".join(problems) + "). Install Chrome or Edge, or run "
        "`uv run playwright install chromium`; JOB_PIPELINE_BROWSER picks one."
    )


def _wait_for_close(pages: list[Any], context: Any) -> None:
    """Leave the browser to the person until they close every tab of it, or the browser (on
    macOS, closing the window leaves the browser running)."""
    try:
        while context.pages:
            context.pages[0].wait_for_event("close", timeout=0)
    except Exception:  # noqa: BLE001 - the browser itself went away
        pass


def _first_line(e: Exception) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0]


def _report(plan: Plan, result: Result, say: Callable[[str], None]) -> None:
    if result.closed:  # nothing in the browser to finish
        say(f"  {result.stopped[:1].upper()}{result.stopped[1:]}, so this form isn't filled.")
        say("  To fill it, run `apply --fill` on this job again.")
        return
    if not result.loaded:
        say(f"  {result.stopped[:1].upper()}{result.stopped[1:]}. Nothing was filled.")
    elif result.stopped and not result.filled:
        say(f"  Stopped: the page shows {result.stopped}. Nothing was filled.")
    elif result.stopped:
        n = len(result.filled)
        say(f"  Stopped: the page shows {result.stopped}, after {n} of {len(plan.steps)} fields.")
    else:
        say(f"  Filled {len(result.filled)} of {len(plan.steps)} fields.")
    for step in result.missing:
        say(f"  Couldn't fill {step.label} ({step.key}): fill it yourself")
    if plan.left:
        say("  Left for you:")
        for label, why in plan.left:
            say(f"    - {' '.join(label.split())} ({why})")
    if result.stopped:
        say("  Take it from here in the browser: complete that step yourself, finish the form,")
        say("  then Submit it yourself.")
    else:
        say("  Check every field and answer what's left, then Submit it yourself.")


@dataclass(frozen=True)
class Tab:
    """One form to fill in its own tab: its url and plan, and the lines said before it (a
    heading naming the job, then notes such as where its essay drafts are)."""

    url: str
    plan: Plan
    heading: str = ""
    notes: tuple[str, ...] = ()


@contextmanager
def _guarded(page: Any) -> Iterator[None]:
    """Block submitting (_GUARD) in page, and in any page it goes on to, while the with block
    runs; after it the person's own Submit works. Raises, before the with block runs, when it
    can't be turned on."""
    script = page.add_init_script(_GUARD_NEXT)
    try:
        page.evaluate(_GUARD, True)
        yield
    finally:
        # the script first, so that a page opened after the second call has no block to lift
        for release in (script.close, lambda: page.evaluate(_GUARD, False)):
            try:
                release()
            except Exception:  # noqa: BLE001 - the page went away: nothing to release
                pass


def _fill_page(page: Any, tab: Tab) -> Result:
    """Load tab's form in page and carry out its plan, stopping at a blocker on the page or when
    the person closes it."""
    result = Result()
    try:
        page.goto(tab.url, wait_until="domcontentloaded", timeout=_NAVIGATE_MS)
    except Exception as e:  # noqa: BLE001 - offline, or the board is down: hand it over
        result.loaded, result.closed = False, _is_closed(page, e)
        result.stopped = _TAB_CLOSED if result.closed else f"the form didn't load: {_first_line(e)}"
        return result
    _settle(page)
    _wait_for_form(page, tab.plan)
    result.stopped = _blocked(page)
    if not result.stopped:
        try:
            with _guarded(page):
                _carry_out(page, tab.plan, result)
        except Exception:  # noqa: BLE001 - closed or navigated away: never fill it unguarded
            result.stopped = _blocked(page) or _NAVIGATED
    result.closed = result.stopped == _TAB_CLOSED
    return result


def _carry_out(page: Any, plan: Plan, result: Result) -> None:
    """Do plan's steps on page into result, until a blocker shows or the person closes it."""
    for step in plan.steps:
        try:
            done = _do(page, step)
        except Exception:  # noqa: BLE001 - hidden, disabled or redrawn: skip it
            done = False
        (result.filled if done else result.missing).append(step)
        result.stopped = _blocked(page)
        if result.stopped:
            break


def hold(
    url: str,
    *,
    profile_dir: Path,
    until: Callable[[Any], None],
    channel: str | None = None,
    headless: bool = False,
) -> None:
    """Open url in a browser on profile_dir for the person, call until(page) while it stays
    open, then close it, so the profile is free for the next browser (--agent-fill's agent
    clears nothing itself: the person signs in here and its cookies stay in the profile).
    Nothing is filled or clicked. FillError when no browser can start."""
    check()
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        context = _launch(p, profile_dir, channel, headless)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=_NAVIGATE_MS)
            except Exception:  # noqa: BLE001 - offline or slow: the person can still navigate
                pass
            until(page)
        finally:
            try:
                context.close()
            except Exception:  # noqa: BLE001 - the person already closed it
                pass


# Chromium writes the debugging port it picked, then its path, to this file in its profile.
_PORT_FILE = "DevToolsActivePort"
_PORT_MS = 10_000


def _debug_endpoint(text: str) -> str | None:
    """The DevTools address in _PORT_FILE's text; None until the browser has written it whole."""
    port, _, path = text.strip().partition("\n")
    if not port.isdigit() or not path.startswith("/"):
        return None
    return f"ws://127.0.0.1:{port}{path.strip()}"


@dataclass
class Shared:
    """The one browser --agent-fill's runs fill their forms in, each in its own tab. Each
    run's Playwright MCP attaches at endpoint and only detaches when its agent ends, so the
    filled forms stay open."""

    endpoint: str
    context: Any
    blocked: int = 0  # the tries at submitting a form the last no_submit stopped
    still_blocked: int = 0  # the tabs it couldn't be lifted in

    def listen(self) -> None:
        """Take in, for a moment, what the browser has to tell this process. Call it over and
        over while another process works in the browser: Playwright waits to be heard, and
        otherwise the fourth tab or so opened there never loads."""
        try:
            self.context.pages[0].wait_for_timeout(_LISTEN_MS)
        except Exception:  # noqa: BLE001 - that tab was closed, or the browser
            time.sleep(_LISTEN_MS / 1000)

    def _count(self, source: Any) -> None:
        self.blocked += 1

    def _set_block(self, on: bool) -> int:
        """Turn the block on or off in every document open now; how many tabs it couldn't be."""
        failed = 0
        for page in self.context.pages:
            for frame in page.frames:
                try:
                    frame.locator(":root").evaluate(_NO_SUBMIT, on, timeout=_FRAME_MS)
                except Exception:  # noqa: BLE001 - it closed, or its page hangs
                    if not page.is_closed() and not frame.is_detached():
                        failed += 1
                        break
        return failed

    @contextmanager
    def no_submit(self) -> Iterator[None]:
        """Block submitting a form (_NO_SUBMIT) in every tab, open now or opened since, while the
        with block runs; after it the same pages submit, without loading again. blocked counts
        what it stopped. FillError, before the with block runs, when it can't be turned on."""
        from playwright.sync_api import Error as PlaywrightError

        self.blocked = self.still_blocked = 0
        try:
            script = self.context.add_init_script(f"({_NO_SUBMIT})(null, true)")
        except PlaywrightError as e:  # the person closed the browser
            raise FillError(f"couldn't block submitting in the browser: {_first_line(e)}") from None
        try:
            if failed := self._set_block(True):
                raise FillError(f"couldn't block submitting in {failed} of the browser's tabs")
            yield
        finally:
            try:
                script.close()
                self.listen()  # hear of the agent's last tab and the last try
                self.still_blocked = self._set_block(False)
            except PlaywrightError:  # the person closed the browser
                pass

    def show(self, url: str, until: Callable[[Any], None]) -> None:
        """hold, in a tab of this browser: open url for the person, call until(page), then close
        that tab. Its cookies are there for the agent's next run."""
        try:
            page = self.context.new_page()
        except Exception as e:  # noqa: BLE001 - the person closed the browser
            raise FillError(f"the browser closed: {_first_line(e)}") from None
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=_NAVIGATE_MS)
        except Exception:  # noqa: BLE001 - offline or slow: the person can still navigate
            pass
        until(page)
        try:
            page.close()
        except Exception:  # noqa: BLE001 - the person already closed it
            pass

    def wait(self) -> None:
        """Leave the browser to the person until they close it."""
        _wait_for_close([], self.context)


@contextmanager
def shared(
    *, profile_dir: Path, channel: str | None = None, headless: bool = False
) -> Iterator[Shared]:
    """A browser on profile_dir that other processes on this computer can attach to while the
    block runs; it closes after. It opens public sites only (browser_proxy), for the person too.
    FillError when no browser can start."""
    check()
    from playwright.sync_api import sync_playwright

    port_file = profile_dir / _PORT_FILE
    port_file.unlink(missing_ok=True)  # an earlier browser's
    args = ["--remote-debugging-port=0", *browser_proxy.BROWSER_ARGS]
    with browser_proxy.running() as proxy, sync_playwright() as p:
        context = _launch(p, profile_dir, channel, headless, args, proxy)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            deadline = time.monotonic() + _PORT_MS / 1000
            endpoint = None
            while endpoint is None and time.monotonic() < deadline:
                try:
                    endpoint = _debug_endpoint(port_file.read_text(encoding="utf-8"))
                except OSError:  # not written yet
                    pass
                if endpoint is None:
                    page.wait_for_timeout(_POLL_MS)
            if endpoint is None:
                raise FillError("the browser didn't open a port for the browser agent")
            browser = Shared(endpoint, context)
            context.expose_binding(_BLOCKED, browser._count)
            yield browser
        finally:
            try:
                context.close()
            except Exception:  # noqa: BLE001 - the person already closed it
                pass


def run(
    tabs: list[Tab],
    *,
    profile_dir: Path,
    channel: str | None = None,
    headless: bool = False,
    say: Callable[[str], None] = print,
    hand_over: Callable[[list[Any], Any], None] | None = None,
) -> list[Result]:
    """Open each tab's form in its own tab of one browser on profile_dir, one after another:
    carry out its plan and report on it. A blocker on a page, before or after any step, or the
    person closing its tab, stops that tab's fill there and only that tab's. Then hand the
    browser over once (by default: wait for the person to close it). One Result per tab, in
    order. FillError when no browser can start."""
    check()
    from playwright.sync_api import sync_playwright

    results: list[Result] = []
    with sync_playwright() as p:
        context = _launch(p, profile_dir, channel, headless)
        try:
            pages: list[Any] = []
            for i, tab in enumerate(tabs):
                if tab.heading:
                    say(tab.heading + (f" (tab {i + 1} of {len(tabs)})" if len(tabs) > 1 else ""))
                for note in tab.notes:
                    say(note)
                try:
                    blank = context.pages[0] if not pages and context.pages else None
                    page = blank or context.new_page()
                except Exception as e:  # noqa: BLE001 - the person closed the browser
                    why = f"the browser closed before this form opened ({_first_line(e)})"
                    result = Result(stopped=why, loaded=False, closed=True)
                else:
                    pages.append(page)
                    result = _fill_page(page, tab)
                results.append(result)
                _report(tab.plan, result, say)
            if len(tabs) > 1:
                say("Each form is in its own tab. Close the browser when you're done.")
            else:
                say("Close the browser when you're done.")
            (hand_over or _wait_for_close)(pages, context)
        finally:
            try:
                context.close()
            except Exception:  # noqa: BLE001 - the person already closed it
                pass
    return results
