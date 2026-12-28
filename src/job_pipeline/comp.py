"""Compensation: parse pay ranges from posting text and structured ATS fields, pick one.

Every function is pure. Equity and bonus never carry a usable number in postings, so equity is a
yes/no flag and bonus/commission/OTE amounts are never treated as base pay.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields, replace

_HOURS_PER_YEAR = 2080
_PER_YEAR = {"year": 1, "hour": _HOURS_PER_YEAR, "week": 52, "month": 12}


@dataclass(frozen=True)
class Pay:
    min: float
    max: float
    currency: str = "USD"
    interval: str = "year"  # year | hour | week | month
    basis: str = "text"  # structured | text | llm
    has_equity: bool = False
    location: str = ""  # location label the range applies to, if stated

    @property
    def annual_min(self) -> float:
        return self.min * _PER_YEAR.get(self.interval, 1)

    @property
    def annual_max(self) -> float:
        return self.max * _PER_YEAR.get(self.interval, 1)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> Pay:
        known = {f.name for f in fields(cls)}
        kw = {k: v for k, v in d.items() if k in known}
        kw["min"] = float(kw["min"])
        kw["max"] = float(kw["max"])
        kw["location"] = place_label(kw.get("location"))  # saved before labels were cleaned
        return cls(**kw)


# ---------------------------------------------------------------- text parsing

_CODES = (
    "USD CAD AUD NZD SGD HKD GBP EUR CHF INR JPY KRW SAR AED ILS MXN BRL PLN SEK NOK DKK CNY"
).split()
_SYMBOLS = {
    "US$": "USD", "$": "USD", "CA$": "CAD", "C$": "CAD", "AU$": "AUD", "A$": "AUD",
    "NZ$": "NZD", "S$": "SGD", "SG$": "SGD", "HK$": "HKD", "£": "GBP", "€": "EUR",
    "₹": "INR", "¥": "JPY", "₩": "KRW",
}  # fmt: skip
_CODE = "|".join(_CODES)
_SYM = "|".join(re.escape(k) for k in sorted(_SYMBOLS, key=len, reverse=True))
_THOUSANDS = {"k", "thousand"}
_BIG = r"m{1,2}|mn|million|bn?|billion|t|tn|trillion"
_TOKEN_RE = re.compile(
    rf"(?<![\w.,$£€])(?:(?P<code1>{_CODE})\s?)?(?P<sym>{_SYM})?\s?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{1,3}(?:\.\d{3})+(?![\d.])|\d+(?:\.\d+)?)"
    rf"(?:\s?(?P<mult>(?i:k|thousand|{_BIG}))(?![A-Za-z]))?"
    rf"(?:\s?(?P<code2>{_CODE})\b)?"
)
# An interval may be written on both ends: "$50/hour - $60/hour".
_UNIT = r"(?:(?:/\s*|\bper\s+|\ban?\s+)(?:hour|hr|week|wk|year|yr|annum|month|mo)\b\.?)"
_SEP_RE = re.compile(rf"\s*{_UNIT}?\s*(?P<sep>-|–|—|‒|−|~|\bto\b|\band\b)\s*", re.I)
_LEADING_UNIT_RE = re.compile(rf"\s*{_UNIT}", re.I)
_DOT_THOUSANDS_RE = re.compile(r"\d{1,3}(?:\.\d{3})+")

_PAY_KEYWORD_RE = re.compile(
    r"\b(?:salary|salaries|pay|base|compensation|range|wages?|annually|per hour|hourly|ote"
    r"|per annum|remuneration)\b",
    re.I,
)
_HOUR_RE = re.compile(r"(?:/\s*|\bper\s+|\ban?\s+)(?:hour|hr)\b|\bhourly\b", re.I)
# Not how long or how often the work is: "40 hours per week", "3 days a week", "paid bi-weekly".
_WEEK_RE = re.compile(
    r"(?<!hours)(?<!hours )(?<!hrs)(?<!hrs )(?<!days)(?<!days )"
    r"(?:/\s*|\bper\s+|\ba\s+)(?:week|wk)\b|(?<!bi-)(?<!bi )(?<!hours )\bweekly\b",
    re.I,
)
_MONTH_RE = re.compile(r"(?:/\s*|\bper\s+|\ba\s+)(?:month|mo)\b|\bmonthly\b", re.I)
_YEAR_RE = re.compile(
    r"(?:/\s*|\bper\s+|\ba\s+)(?:year|yr|annum)\b|\bannual(?:ly)?\b|\byearly\b", re.I
)
# The latest of these before an amount decides whether it is base pay or something else.
_BASE_RE = re.compile(
    r"\b(?:salary|salaries|base|pay|wages?|hourly|compensation|range|rate)\b", re.I
)
_NON_BASE_RE = re.compile(
    r"\b(?:ote|on[- ]target|commissions?|bonus(?:es)?|sign[- ]?on|signing|incentives?"
    r"|relocation|referral|stipend|allowance|raised?|raising|valuations?|valued|valuing"
    r"|funding|investors?|revenue|arr|aum|assets)\b",
    re.I,
)
# Wording right after an amount that says it is not base pay ("$30,000 signing bonus",
# "$50,000 in RSUs", "$8-10M ARR"). A noun followed by its own amount ("(OTE $300,000)") labels
# that amount instead, so it does not count.
_NON_BASE_ADJ = (
    r"(?:(?:annual|yearly|monthly|quarterly|performance|signing|sign[- ]?on|retention|target"
    r"|relocation|referral|one[- ]time|year[- ]end|cash|discretionary|housing|learning"
    r"|education|wellness|travel|equipment|home[- ]office)\s+)*"
)
_NON_BASE_NOUN = (
    r"(?:ote|on[- ]target|commissions?|bonus(?:es)?|stipends?|allowances?|relocation"
    r"|sign[- ]?on|signing|revenue|arr|aum|assets|funding|series|valuation|angels?|investors?"
    r"|(?:equity|rsus?|stock)\s+(?:grants?|awards?|packages?)"
    # what odd hours add to the base: "$12 per hour shift differential"
    r"|(?:(?:shift|day|evening|night|overnight|weekend|holiday|and|or)\s+)*"
    r"(?:differentials?|premiums?))\b"
)
_NOT_AN_AMOUNT = r"(?!\s*(?::|of|is)?\s*[$£€\d])"
_NON_BASE_AFTER_RE = re.compile(
    rf"^\s{{0,3}}{_UNIT}?\s*(?:(?:(?:in|of|from)\s+)?{_NON_BASE_ADJ}{_NON_BASE_NOUN}"
    rf"|(?:in|of)\s+(?:equity|rsus?|stock)\b){_NOT_AN_AMOUNT}",
    re.I,
)
_NON_BASE_BRACKET_RE = re.compile(rf"^\s*[(\[]\s*{_NON_BASE_ADJ}{_NON_BASE_NOUN}\s*[)\],;]", re.I)
_INTERVALS = (("hour", _HOUR_RE), ("week", _WEEK_RE), ("month", _MONTH_RE), ("year", _YEAR_RE))
# Words that may stand between an amount and its interval: "$25 - $30 USD (base pay) per hour".
_BEFORE_INTERVAL_RE = re.compile(
    rf"(?:[\s,:()\[\]+*–—-]|\b(?:{_CODE}|base|salary|pay|wages?|rate|compensation|gross|doe"
    r"|and up)\b)*",
    re.I,
)
_SENTENCE_END_RE = re.compile(r"[.!?;](?=\s|$)")
# Where the text after an amount turns to something else: "$90,000 plus monthly stipend",
# "$50 to $60, annual bonus".
_OTHER_PAY_RE = re.compile(
    rf"{_SENTENCE_END_RE.pattern}|\s\+\s|\b(?:plus|with|and(?!\s+up\b))\b"
    rf"|\b(?:hourly|monthly|annual|yearly)\s+{_NON_BASE_ADJ}(?:{_NON_BASE_NOUN}|equity\b)",
    re.I,
)
# A fellowship's weekly stipend is its pay; one for a cost ("weekly travel stipend") is a perk.
_PERK = (
    r"(?:housing|relocation|travel|commut\w+|transport\w*|parking|meals?|food|lunch|learning"
    r"|education|wellness|equipment|internet|phone|office|childcare)"
)
_STIPEND_BEFORE_RE = re.compile(
    rf"(?<!\w)(?P<perk>{_PERK}\s+)?stipends?\b(?!\s+(?:for|towards?)\s+{_PERK})[^.;\n]*$", re.I
)
_STIPEND_AFTER_RE = re.compile(
    rf"^\s{{0,3}}{_UNIT}?\s*(?:(?:weekly|base)\s+)*stipends?\b"
    rf"(?!\s+(?:for|towards?)\s+{_PERK})",
    re.I,
)
_EQUITY_RE = re.compile(
    r"\bequity\b|\brsus?\b|restricted stock|stock options?|stock (?:awards?|grants?)", re.I
)

_MIN_ANNUAL = 20_000  # full time, so $9.62 an hour
_MAX_ANNUAL = 2_000_000


@dataclass(frozen=True)
class _Tok:
    start: int
    end: int
    value: float
    mult: str  # "", "k" or "big"
    currency: str  # "" when no symbol/code was written


def _tokens(text: str) -> list[_Tok]:
    out = []
    for m in _TOKEN_RE.finditer(text):
        num = m["num"].replace(",", "")
        mult = (m["mult"] or "").lower()
        if not mult and _DOT_THOUSANDS_RE.fullmatch(num):
            num = num.replace(".", "")  # "€150.000"
        value = float(num)
        kind = "k" if mult in _THOUSANDS else ("big" if mult else "")
        if kind == "k":
            value *= 1e3
        sym = m["sym"] or ""
        # A bare "$" stays "$" here and is resolved from context in _currency().
        currency = m["code1"] or m["code2"] or ("$" if sym == "$" else _SYMBOLS.get(sym, ""))
        out.append(_Tok(m.start(), m.end(), value, kind, currency))
    return out


def _interval(text: str, start: int, end: int, top: float, floor: int, ceil: int) -> str | None:
    """Interval next to the amount: right after it, else before it in its sentence.

    With neither, an amount the size of a salary is yearly. A smaller one takes an interval
    from the rest of its sentence, else from earlier on the line.

    Only text between this range and its neighbouring amounts (`floor`, `ceil`) is read, so
    "$40/hr; salary: $120,000" does not make the salary hourly.
    """
    after = text[end:ceil].split("\n", 1)[0]
    if other := _OTHER_PAY_RE.search(after):
        after = after[: other.start()]
    skipped = _BEFORE_INTERVAL_RE.match(after).end()
    for name, rx in _INTERVALS:
        if rx.match(after, skipped):
            return name
    # Further off, "week" may be about the hours, so it counts only for an amount that fits it.
    intervals = [(n, rx) for n, rx in _INTERVALS if n != "week" or _plausible(top, top, n)]
    line_start = text.rfind("\n", 0, start) + 1
    before = text[max(line_start, start - 80, floor) : start]
    sentence = max((m.end() for m in _SENTENCE_END_RE.finditer(before)), default=0)
    found = [(m.start(), name) for name, rx in intervals for m in rx.finditer(before)]
    if found and max(found)[0] >= sentence:
        return max(found)[1]
    if top >= _MIN_ANNUAL:
        return "year"
    later = [(m.start(), name) for name, rx in intervals for m in [rx.search(after[:30])] if m]
    if later:
        return min(later)[1]
    if found:
        return max(found)[1]
    return "year" if top >= 1000 else None


def _currency(text: str, start: int, first: _Tok, second: _Tok | None) -> str:
    written = [t.currency for t in (first, second) if t and t.currency]
    if not written:
        return ""
    codes = [c for c in written if c != "$"]
    if codes:
        return codes[0]
    # Bare "$": a currency code earlier on the line ("Hiring Range in CAD from: $...") wins.
    line_start = text.rfind("\n", 0, start) + 1
    before = text[max(line_start, start - 60) : start]
    stated = re.findall(rf"\b(?:{_CODE})\b", before)
    return stated[-1] if stated else "USD"


def _plausible(lo: float, hi: float, interval: str) -> bool:
    if hi < lo:
        return False
    per_year = _PER_YEAR[interval]
    return _MIN_ANNUAL <= lo * per_year and hi * per_year <= _MAX_ANNUAL


def _is_base(text: str, start: int, end: int) -> bool:
    """False when the nearest wording marks the amount as bonus, OTE, funding, revenue..."""
    after = text[end : end + 40]
    if _NON_BASE_AFTER_RE.search(after) or _NON_BASE_BRACKET_RE.search(after):
        return False
    before = text[max(0, start - 80) : start]
    last_base = max((m.end() for m in _BASE_RE.finditer(before)), default=-1)
    last_other = max((m.end() for m in _NON_BASE_RE.finditer(before)), default=-1)
    return last_other < last_base or last_other == -1


def _is_stipend(text: str, start: int, end: int) -> bool:
    """Whether the amount is a stipend paid as the wage, not one towards some cost."""
    if _STIPEND_AFTER_RE.search(text[end : end + 60]):
        return True
    before = text[max(0, start - 80) : start]
    others = [m for m in _NON_BASE_RE.finditer(before)]
    if not others or others[-1][0].lower() != "stipend":
        return False
    m = _STIPEND_BEFORE_RE.search(before)
    after = text[end : end + 40]
    other_after = _NON_BASE_AFTER_RE.search(after) or _NON_BASE_BRACKET_RE.search(after)
    return bool(m and not m["perk"] and not other_after)


def _has_keyword(text: str, start: int, end: int) -> bool:
    return bool(_PAY_KEYWORD_RE.search(text[max(0, start - 150) : end + 150]))


# "Equity" as a value, not a stake: "diversity, equity and inclusion", "Equity, Diversity and
# Inclusion", "pay equity", "health equity".
_VALUE_EQUITY_BEFORE_RE = re.compile(
    r"(?:diversity|inclusion)\W{0,3}$|\b(?:pay|health|racial|gender|social|educational)\s+$", re.I
)
_VALUE_EQUITY_AFTER_RE = re.compile(
    r"^\W{0,3}(?:(?:&|and)\s+)?(?:inclusion|belonging|diversity)", re.I
)


def _has_equity(text: str, start: int, end: int) -> bool:
    window = text[max(0, start - 150) : end + 300]
    for m in _EQUITY_RE.finditer(window):
        is_value = m[0].lower() == "equity" and (
            _VALUE_EQUITY_BEFORE_RE.search(window[max(0, m.start() - 15) : m.start()])
            or _VALUE_EQUITY_AFTER_RE.search(window[m.end() : m.end() + 15])
        )
        if not is_value:
            return True
    return False


_LABEL_BREAK_RE = re.compile(r"\n| / | \| |•|·|;")
_LABEL_STOP_RE = re.compile(r"\d|\b(?:level|zone|tier|grade|band|step|up to|between)\b", re.I)


def _label(text: str, start: int) -> str:
    """Location label written just before a range ("USA, NY, New York - ", "New York, NY: ")."""
    breaks = [m.end() for m in _LABEL_BREAK_RE.finditer(text, max(0, start - 120), start)]
    seg = text[breaks[-1] if breaks else max(0, start - 120) : start]
    seg = seg.rstrip(" \t-–—:").rsplit(": ", 1)[-1].strip()
    if not 2 <= len(seg) <= 60 or _LABEL_STOP_RE.search(seg) or _PAY_KEYWORD_RE.search(seg):
        return ""
    words = seg.replace(",", " ").split()
    placeish = "," in seg or "remote" in seg.lower() or all(w[0].isupper() for w in words)
    return seg if placeish else ""


_PAY_WORD = (
    r"(?:annual(?:ized|ly)?|yearly|monthly|weekly|hourly|salary|salaries|pay|compensation|wages?"
    r"|stipends?)"
)
_PAY_FILLER = (
    r"(?:the|our|base|total|target|estimated|expected|starting|gross|cash|full[- ]time"
    r"|ranges?|rates?|bands?)"
)
_PAY_WORDING_RE = re.compile(
    rf"\b(?:{_PAY_FILLER}\s+)*{_PAY_WORD}(?:\s+(?:{_PAY_FILLER}|{_PAY_WORD}))*\b", re.I
)
_LABEL_CODE_RE = re.compile(rf"\b(?:{_CODE})\b")
_EMPTY_BRACKETS_RE = re.compile(r"\(\s*\)|\[\s*\]")


def place_label(label: object) -> str:
    """The place or zone a board's title for a range names, without its pay wording:
    "Annual Salary:" -> "", "Zone 1 Pay Range" -> "Zone 1", "Austin" -> "Austin"."""
    text = " ".join(str(label or "").split())
    left = _PAY_WORDING_RE.sub(" ", text)
    if left != text:
        left = _EMPTY_BRACKETS_RE.sub(" ", _LABEL_CODE_RE.sub(" ", left))
        left = re.sub(r"^[\s:,;–—-]*(?:for|in)\s+", "", left, flags=re.I)
        if not re.search(r"[A-Z]", left):
            return ""  # the rest of a sentence, "for this role is"
    return " ".join(left.split()).strip(" -–—:,;|/")


def parse_pay(text: str, *, typed: bool = False) -> list[Pay]:
    """Every base-pay range stated in text (single values become min == max).

    typed: the person wrote text as the pay itself, so any positive hourly or weekly amount
    counts; in a posting one too low or too high to be a wage is some other amount.
    """
    toks = _tokens(text)
    out: list[Pay] = []

    def add(i: int, j: int) -> Pay | None:
        # The neighbouring amounts bound the text read for this one's interval.
        floor = max((t.end for t in toks[:i] if t.currency), default=0)
        if unit := _LEADING_UNIT_RE.match(text, floor):
            floor = unit.end()  # "$40/hr; salary: ..." - "/hr" belongs to $40
        ceil = min((t.start for t in toks[j + 1 :] if t.currency), default=len(text))
        # "3,850 USD / 2,310 GBP / 4,300 CAD per week": one interval for the whole list.
        k = j
        while (
            k + 1 < len(toks)
            and toks[k].currency
            and toks[k + 1].currency not in ("", toks[k].currency)
            and text[toks[k].end : toks[k + 1].start].strip() == "/"
        ):
            k += 1
        unit_at = toks[j].end
        if k > j:
            stop = min((t.start for t in toks[k + 1 :] if t.currency), default=len(text))
            if any(
                rx.match(text[:stop], _BEFORE_INTERVAL_RE.match(text, toks[k].end, stop).end())
                for _, rx in _INTERVALS
            ):
                unit_at, ceil = toks[k].end, stop
        pay = _make(text, toks[i], toks[j] if j > i else None, floor, unit_at, ceil, typed)
        if pay and pay not in out:
            out.append(pay)
        return pay

    i = 0
    while i < len(toks):
        first = toks[i]
        second = toks[i + 1] if i + 1 < len(toks) else None
        sep = _SEP_RE.fullmatch(text[first.end : second.start]) if second else None
        # A rejected "$X - $Y" is not pay at all. Only a bare leading number ("Zone 1 -
        # $150,000 - ...") or a pair joined by "and" ("$150,000 and $25,000 sign-on") is split.
        if sep and (add(i, i + 1) or (first.currency and sep["sep"].lower() != "and")):
            i += 2
            continue
        add(i, i)
        i += 1
    return out


def _make(
    text: str,
    first: _Tok,
    second: _Tok | None,
    floor: int,
    unit_at: int,
    ceil: int,
    typed: bool,
) -> Pay | None:
    """The range as Pay, its interval read from unit_at on; None when it isn't base pay."""
    start, end = first.start, (second or first).end
    lo, hi = first.value, (second or first).value
    if "big" in (first.mult, second.mult if second else ""):
        return None
    if second and second.mult == "k" and not first.mult and lo < 1000:
        lo *= 1e3  # "$150-200K"
    currency = _currency(text, start, first, second)
    if not currency:
        return None
    interval = _interval(text, start, unit_at, hi, floor, ceil)
    if interval is None:
        return None
    base = _has_keyword(text, start, end) and _is_base(text, start, end)
    if not base and not (interval == "week" and _is_stipend(text, start, end)):
        return None
    any_wage = typed and interval in ("hour", "week") and 0 < lo <= hi and math.isfinite(hi)
    if not any_wage and not _plausible(lo, hi, interval):
        return None
    return Pay(
        min=lo,
        max=hi,
        currency=currency,
        interval=interval,
        has_equity=_has_equity(text, start, end),
        location=_label(text, start),
    )


# ---------------------------------------------------------------- structured ATS fields

_ASHBY_INTERVALS = {"1 YEAR": "year", "1 HOUR": "hour", "1 WEEK": "week", "1 MONTH": "month"}
_LEVER_INTERVALS = {
    "per-year-salary": "year",
    "per-hour-wage": "hour",
    "per-week-salary": "week",
    "per-month-salary": "month",
}


def _structured(lo, hi, currency, interval, **kw) -> Pay | None:
    """A structured range; a one-sided range becomes min == max. None when unusable."""
    lo, hi = (lo if lo is not None else hi), (hi if hi is not None else lo)
    if lo is None or interval is None:
        return None
    try:
        lo, hi = float(lo), float(hi)
    except (TypeError, ValueError):
        return None
    if hi <= 0 or hi < lo:
        return None
    pay = Pay(lo, hi, currency=(currency or "USD").upper(), interval=interval,
              basis="structured", **kw)  # fmt: skip
    # A placeholder range ("100-200" cents read as $1-$2/hour) is not pay; dropping it lets the
    # caller fall back to the range in the posting text.
    return pay if pay.annual_max >= _MIN_ANNUAL else None


def _ashby_pays(components: list, label: str) -> list[Pay]:
    components = [c for c in components or [] if isinstance(c, dict)]
    equity = any(str(c.get("compensationType", "")).startswith("Equity") for c in components)
    out = []
    for c in components:
        if c.get("compensationType") != "Salary":
            continue  # commission and equity are not base pay
        pay = _structured(
            c.get("minValue"),
            c.get("maxValue"),
            c.get("currencyCode"),
            _ASHBY_INTERVALS.get(c.get("interval", "")),
            has_equity=equity,
            location=place_label(label),
        )
        if pay:
            out.append(pay)
    return out


def from_ashby(compensation: dict | None) -> list[Pay]:
    """Ashby posting-api `compensation` (includeCompensation=true): one Pay per tier salary."""
    if not compensation:
        return []
    out = []
    for tier in compensation.get("compensationTiers") or []:
        if isinstance(tier, dict):
            out += _ashby_pays(tier.get("components"), tier.get("title") or "")
    if not out:
        out = _ashby_pays(compensation.get("summaryComponents"), "")
    return out


def from_greenhouse(pay_input_ranges: list[dict] | None) -> list[Pay]:
    """Greenhouse `pay_input_ranges` (pay_transparency=true). Amounts are in cents."""
    out = []
    for r in pay_input_ranges or []:
        if not isinstance(r, dict):
            continue
        try:
            lo, hi = (
                None if v is None else float(v) / 100
                for v in (r.get("min_cents"), r.get("max_cents"))
            )
        except (TypeError, ValueError):
            continue
        top = hi if hi is not None else lo
        if top is None:
            continue
        title = str(r.get("title") or "")
        interval = "year" if top >= 1000 else "hour"
        if _WEEK_RE.search(title) and _plausible(top, top, "week"):
            interval = "week"
        pay = _structured(
            lo,
            hi,
            r.get("currency_type"),
            interval,
            location=place_label(title),
        )
        if pay:
            out.append(pay)
    return out


def from_lever(salary_range: dict | None) -> list[Pay]:
    """Lever `salaryRange` {min, max, currency, interval}."""
    if not salary_range:
        return []
    pay = _structured(
        salary_range.get("min"),
        salary_range.get("max"),
        salary_range.get("currency"),
        _LEVER_INTERVALS.get(salary_range.get("interval", "")),
    )
    return [pay] if pay else []


# ---------------------------------------------------------------- choosing one range

# "or"/"and" only between words, so the state code in "Portland, OR" survives
_PLACE_SPLIT_RE = re.compile(r"\s*(?:[,;/|&]|\s-\s|\s–\s|(?<=\w)\s+(?:or|and)\s+(?=\w))\s*", re.I)
_NOT_A_PLACE = {"us", "usa", "u.s.", "united states", "united states of america"}
_COUNTRY_SUFFIX_RE = re.compile(r"\s+(?:usa|u\.s\.|us|united states(?: of america)?)$")


def _places(text: str) -> tuple[set[str], set[str]]:
    """Place phrases and two-letter region codes in a location or label:
    "USA, NY, New York" -> ({"new york"}, {"ny"})."""
    text = re.sub(r"\([^)]*\)", " ", text.lower())
    parts = [" ".join(p.split()) for p in _PLACE_SPLIT_RE.split(text)]
    parts = [_COUNTRY_SUFFIX_RE.sub("", p) for p in parts if p not in _NOT_A_PLACE]
    places = {p for p in parts if len(p) > 2}
    regions = {p for p in parts if len(p) == 2 and p.isalpha()}
    return places, regions


def _same_place(a: str, b: str) -> bool:
    return a == b or a.startswith(b + " ") or b.startswith(a + " ")


# Separators between whole places ("Portland, OR; Augusta, ME"); commas stay inside one place.
_GROUP_SPLIT_RE = re.compile(r"[;/|&]|\s-\s|\s–\s|(?<=\w)\s+(?:or|and)\s+(?=\w)", re.I)


def _matches(location: str, label: str) -> bool:
    """Same city, and the same state/region when both sides name one. Each place of a
    multi-place label is paired with its own state ("Portland, OR; Augusta, ME")."""
    for loc_group in _GROUP_SPLIT_RE.split(location):
        places, regions = _places(loc_group)
        for label_group in _GROUP_SPLIT_RE.split(label):
            label_places, label_regions = _places(label_group)
            if regions and label_regions and not regions & label_regions:
                continue
            if any(_same_place(p, q) for p in places for q in label_places):
                return True
    return False


def choose(pays: list[Pay], locations: Iterable[str] = ()) -> Pay | None:
    """The USD range to rank by: the one labelled for the best location, else the lowest."""
    usd = [p for p in pays if p.currency == "USD"]
    if not usd:
        return None
    equity = any(p.has_equity for p in pays)
    picked = next(
        (p for loc in locations for p in usd if p.location and _matches(loc, p.location)),
        None,
    ) or min(usd, key=lambda p: p.annual_min)
    return replace(picked, has_equity=equity)
