"""Public job aggregator discovery across any industry or occupation.

Searches pluggable, mockable public aggregator adapters (without login, CAPTCHA, or anti-bot
bypass) driven by a user's profile and preferences, resolves candidate hits to canonical
company career-site or ATS-board URLs via ``boards.py`` and ``sources/``, and discards any
hit that remains aggregator-only.

Given an AI backend (``discover(ai=...)``; for a web user always that user's own AI,
``llm.user_backend``, never the server's keys or CLI logins), a hit whose company's board none
of that finds is looked up by the AI (``llm.find_board``, the agent the survey's company pull
uses, the company name fenced as data), its answer checked by ``boards.check``, and the hit
resolved again against the board it found: at most ``MAX_AI_LOOKUPS`` companies per run, each
once. ``llm.AISetupRequired`` stops the run; any other AI failure leaves that hit unresolved.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

from . import boards, http, link_check, llm, location, match, onboarding, posting, qualify
from .companies import is_job_board
from .db import norm
from .models import Job
from .prefs import Prefs, workplace_key
from .sources import Source


@dataclass(frozen=True)
class SearchQuery:
    """Search criteria built from a user's profile and preferences across any occupation."""

    keywords: tuple[str, ...] = ()
    location: str = ""
    remote: bool = False
    workplace: frozenset[str] = frozenset()
    level: str = ""
    fields: tuple[str, ...] = ()
    countries: frozenset[str] = frozenset()


@dataclass
class CandidateHit:
    """Raw candidate job hit returned by a public aggregator adapter."""

    title: str
    company: str
    url: str
    location: str = ""
    description: str = ""
    aggregator: str = ""
    canonical_url: str = ""
    apply_url: str = ""
    careers_url: str = ""
    workplace: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class DiscoveredJob:
    """Candidate hit resolved to a canonical company career-site or ATS-board URL."""

    job: Job
    aggregator: str
    aggregator_url: str
    canonical_url: str
    resolution: str
    board_entry: dict[str, Any] | None = None
    listed: bool = False  # the board's own listing has the posting: nobody only said it does


MAX_AI_LOOKUPS = 5  # companies per run whose board the AI is asked for


@dataclass
class DiscoveryResult:
    """Outcome of searching public aggregator adapters and resolving canonical URLs."""

    discovered: list[DiscoveredJob] = field(default_factory=list)
    discarded: list[tuple[CandidateHit, str]] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    fetched: int = 0
    # Each company whose board the AI was asked for, and what came of it.
    ai_lookups: list[tuple[str, str]] = field(default_factory=list)

    @property
    def jobs(self) -> list[Job]:
        """Resolved canonical Job objects."""
        return [d.job for d in self.discovered]


@runtime_checkable
class AggregatorAdapter(Protocol):
    """A public aggregator search source that operates without login or anti-bot bypass."""

    name: str

    def search(self, query: SearchQuery) -> Sequence[CandidateHit | Mapping[str, Any]]:
        """The hits for query. An adapter may list what failed on the way in its own errors."""
        ...


def _dedupe_texts(values: Sequence[str]) -> tuple[str, ...]:
    seen: dict[str, str] = {}
    for raw in values:
        if isinstance(raw, str) and (clean := " ".join(raw.split())):
            seen.setdefault(clean.lower(), clean)
    return tuple(seen.values())


def build_query(
    prefs: Prefs | None = None,
    answers: Mapping[str, object] | None = None,
    *,
    extra_queries: Sequence[str] = (),
) -> SearchQuery:
    """Build a SearchQuery from a user's profile answers and/or Prefs across any industry."""
    prefs = prefs or Prefs()
    ans = answers or {}

    raw_titles = list(ans.get("titles") if isinstance(ans.get("titles"), list) else ())
    raw_titles.extend(prefs.titles)
    titles = _dedupe_texts(raw_titles)

    raw_fields = list(ans.get("fields") if isinstance(ans.get("fields"), list) else ())
    fields = _dedupe_texts(raw_fields)

    keyword_pool: list[str] = list(titles)
    if not keyword_pool:
        keyword_pool.extend(fields)
    if not keyword_pool and isinstance(ans.get("experiences"), list):
        for exp in ans["experiences"]:
            if isinstance(exp, Mapping) and isinstance(exp.get("title"), str):
                keyword_pool.append(exp["title"])
    keyword_pool.extend(extra_queries)
    keywords = _dedupe_texts(keyword_pool)

    place = prefs.home or onboarding.home(ans)
    raw_workplace = ans.get("workplace")
    ans_workplace = frozenset(
        key
        for w in (raw_workplace if isinstance(raw_workplace, list) else ())
        if (key := workplace_key(str(w)))
    )
    workplace = prefs.workplace or ans_workplace
    level_val = ans.get("experience")
    level = level_val if isinstance(level_val, str) and level_val in match.LEVELS else ""
    countries = prefs.filter_countries or prefs.remote_from

    return SearchQuery(
        keywords=keywords,
        location=place,
        remote="remote" in workplace,
        workplace=workplace,
        level=level,
        fields=fields,
        countries=countries,
    )


def _as_hit(item: CandidateHit | Mapping[str, Any], adapter_name: str) -> CandidateHit:
    if isinstance(item, CandidateHit):
        if not item.aggregator:
            item.aggregator = adapter_name
        return item
    return CandidateHit(
        title=str(item.get("title") or "").strip(),
        company=str(item.get("company") or "").strip(),
        url=str(item.get("url") or "").strip(),
        location=str(item.get("location") or "").strip(),
        description=str(item.get("description") or "").strip(),
        aggregator=str(item.get("aggregator") or adapter_name).strip(),
        canonical_url=str(item.get("canonical_url") or "").strip(),
        apply_url=str(item.get("apply_url") or "").strip(),
        careers_url=str(item.get("careers_url") or "").strip(),
        workplace=str(item.get("workplace") or "").strip(),
        raw=dict(item),
    )


class FixtureAdapter:
    """In-memory mockable adapter for tests and offline fixtures."""

    def __init__(
        self,
        name: str,
        hits: Sequence[CandidateHit | Mapping[str, Any]] | Callable[[SearchQuery], Sequence[Any]],
    ) -> None:
        self.name = name
        self._hits = hits
        self.queries: list[SearchQuery] = []

    def search(self, query: SearchQuery) -> Sequence[CandidateHit | Mapping[str, Any]]:
        self.queries.append(query)
        if callable(self._hits):
            return self._hits(query)
        return list(self._hits)


class FunctionAdapter:
    """Wrap any callable ``(SearchQuery) -> hits`` as an AggregatorAdapter."""

    def __init__(
        self,
        name: str,
        fn: Callable[[SearchQuery], Sequence[CandidateHit | Mapping[str, Any]]],
    ) -> None:
        self.name = name
        self._fn = fn

    def search(self, query: SearchQuery) -> Sequence[CandidateHit | Mapping[str, Any]]:
        return self._fn(query)


class PublicJsonAdapter:
    """Adapter for public unauthenticated JSON job feeds or APIs."""

    def __init__(
        self,
        name: str,
        url: str,
        extract: Callable[[Any, SearchQuery], Sequence[CandidateHit | Mapping[str, Any]]],
        params_for: Callable[[SearchQuery], dict[str, Any] | None] | None = None,
    ) -> None:
        self.name = name
        self.url = url
        self.extract = extract
        self.params_for = params_for

    def search(self, query: SearchQuery) -> Sequence[CandidateHit | Mapping[str, Any]]:
        params = self.params_for(query) if self.params_for else None
        payload = http.get_json(self.url, params=params)
        return self.extract(payload, query)


class PublicRssAdapter:
    """Adapter for public RSS/Atom job feeds without authentication or scraping gates."""

    def __init__(self, name: str, url: str) -> None:
        self.name = name
        self.url = url

    def search(self, query: SearchQuery) -> Sequence[CandidateHit]:
        xml_text = http.get_text(self.url)
        if posting.is_gated(xml_text):
            raise http.FetchError(f"{self.name}: gated by {posting.gate_reason(xml_text)}")
        root = ET.fromstring(xml_text)
        hits: list[CandidateHit] = []
        for item in root.findall(".//item") + root.findall(".//{http://www.w3.org/2005/Atom}entry"):
            title = _xml_text(item, "title")
            link = _atom_link(item) or _xml_text(item, "link")
            company = _xml_text(item, "company") or _xml_text(item, "author")
            raw_desc = _xml_text(item, "description") or _xml_text(item, "summary")
            desc = http.html_to_text(raw_desc)
            loc = _xml_text(item, "location")
            if not _matches_keywords(f"{title} {desc}", query.keywords):
                continue
            embedded = posting.extract_canonical_links(raw_desc, base_url=link, company=company)
            hits.append(
                CandidateHit(
                    title=title,
                    company=company,
                    url=link,
                    location=loc,
                    description=desc,
                    aggregator=self.name,
                    apply_url=embedded[0] if embedded else "",
                )
            )
        return hits


def _xml_text(node: ET.Element, tag: str) -> str:
    el = node.find(tag)
    if el is None:
        el = node.find(f"{{http://www.w3.org/2005/Atom}}{tag}")
    return (el.text or "").strip() if el is not None and el.text else ""


def _atom_link(node: ET.Element) -> str:
    for el in node.findall("{http://www.w3.org/2005/Atom}link"):
        rel = el.attrib.get("rel", "alternate")
        if rel in ("alternate", "") and (href := el.attrib.get("href", "").strip()):
            return href
    return ""


def _matches_keywords(text: str, keywords: tuple[str, ...]) -> bool:
    """Whether text has every word of one of the keywords, inside a longer word or not. C, C++
    and C# must stand as words of their own; any other single Latin letter or digit is
    skipped."""
    if not keywords:
        return True
    folded, have = match.fold(text), set(match.title_words(text))
    for kw in keywords:
        words = [w for w in match.title_words(kw) if len(w) > 1 or w == "c" or not w.isascii()]
        whole = [w for w in words if w == "c" or w.endswith(("+", "#"))]
        if words and have.issuperset(whole) and all(w in folded for w in words):
            return True
    return False


class TheMuseAdapter:
    """Public unauthenticated job search via The Muse public jobs API (all industries)."""

    name = "themuse"
    endpoint = "https://www.themuse.com/api/public/jobs"

    def search(self, query: SearchQuery) -> list[CandidateHit]:
        params: dict[str, Any] = {"page": 1}
        if query.location:
            params["location"] = query.location
        data = http.get_json(self.endpoint, params=params)
        hits: list[CandidateHit] = []
        for item in (data.get("results") or []) if isinstance(data, dict) else []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("name") or "").strip()
            company_raw = item.get("company")
            company = str(
                company_raw.get("name") if isinstance(company_raw, dict) else (company_raw or "")
            ).strip()
            refs = item.get("refs") if isinstance(item.get("refs"), dict) else {}
            url = str(refs.get("landing_page") or "").strip()
            locs = [
                str(loc.get("name") or "").strip()
                for loc in (item.get("locations") or [])
                if isinstance(loc, dict) and loc.get("name")
            ]
            raw_desc = str(item.get("contents") or "")
            desc = http.html_to_text(raw_desc)
            if not _matches_keywords(f"{title} {desc}", query.keywords):
                continue
            embedded = posting.extract_canonical_links(raw_desc, base_url=url, company=company)
            hits.append(
                CandidateHit(
                    title=title,
                    company=company,
                    url=url,
                    location="; ".join(locs),  # location.parse reads a "," as one place
                    description=desc,
                    aggregator=self.name,
                    apply_url=embedded[0] if embedded else "",
                    raw=item,
                )
            )
        return hits


class RemotiveAdapter:
    """Public unauthenticated job search via Remotive's public API, one request per keyword. A
    keyword that fails leaves the others' hits and is noted in errors; when every one fails,
    search raises the last failure."""

    name = "remotive"
    endpoint = "https://remotive.com/api/remote-jobs"

    def __init__(self) -> None:
        self.errors: list[str] = []  # the last search's failed keywords

    def search(self, query: SearchQuery) -> list[CandidateHit]:
        queries = query.keywords[:5] if query.keywords else ("",)
        seen: set[str] = set()
        hits: list[CandidateHit] = []
        self.errors = []
        for kw in queries:
            params = {"search": kw} if kw else None
            try:
                data = http.get_json(self.endpoint, params=params)
            except http.FetchError as e:
                self.errors.append(f"{kw}: {e}" if kw else str(e))
                if len(self.errors) == len(queries):
                    raise
                continue
            for item in (data.get("jobs") or []) if isinstance(data, dict) else []:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                if url and url in seen:
                    continue
                seen.add(url)
                title = str(item.get("title") or "").strip()
                company = str(item.get("company_name") or "").strip()
                raw_desc = str(item.get("description") or "")
                embedded = posting.extract_canonical_links(raw_desc, base_url=url, company=company)
                hits.append(
                    CandidateHit(
                        title=title,
                        company=company,
                        url=url,
                        location=str(item.get("candidate_required_location") or "").strip(),
                        description=http.html_to_text(raw_desc),
                        aggregator=self.name,
                        apply_url=embedded[0] if embedded else "",
                        workplace="remote",
                        raw=item,
                    )
                )
        return hits


class ArbeitnowAdapter:
    """Public unauthenticated job search via Arbeitnow's public job board API."""

    name = "arbeitnow"
    endpoint = "https://www.arbeitnow.com/api/job-board-api"

    def search(self, query: SearchQuery) -> list[CandidateHit]:
        data = http.get_json(self.endpoint)
        hits: list[CandidateHit] = []
        for item in (data.get("data") or []) if isinstance(data, dict) else []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            raw_desc = str(item.get("description") or "")
            desc = http.html_to_text(raw_desc)
            if not _matches_keywords(f"{title} {desc}", query.keywords):
                continue
            company = str(item.get("company_name") or "").strip()
            url = str(item.get("url") or "").strip()
            embedded = posting.extract_canonical_links(raw_desc, base_url=url, company=company)
            hits.append(
                CandidateHit(
                    title=title,
                    company=company,
                    url=url,
                    location=str(item.get("location") or "").strip(),
                    description=desc,
                    aggregator=self.name,
                    apply_url=embedded[0] if embedded else "",
                    workplace="remote" if item.get("remote") else "",
                    raw=item,
                )
            )
        return hits


def default_adapters() -> list[AggregatorAdapter]:
    """Built-in public, unauthenticated job aggregator adapters."""
    return [TheMuseAdapter(), ArbeitnowAdapter(), RemotiveAdapter()]


_DEFAULT_PAGE_FETCH: Any = object()


def _adapter_hosts(adapter: object) -> tuple[str, ...]:
    hosts: list[str] = []
    for attr in ("hosts", "domains"):
        val = getattr(adapter, attr, None)
        if isinstance(val, (list, tuple, set, frozenset)):
            for item in val:
                if isinstance(item, str) and (clean := item.strip().lower().rstrip(".")):
                    hosts.append(clean)
    for attr in ("endpoint", "url"):
        val = getattr(adapter, attr, None)
        if isinstance(val, str) and val.strip():
            try:
                host = (urlsplit(val.strip()).hostname or "").lower().rstrip(".")
            except ValueError:
                host = ""
            if host:
                hosts.append(host)
                for prefix in ("www.", "api.", "feeds.", "rss."):
                    if host.startswith(prefix) and host.count(".") >= 2:
                        hosts.append(host[len(prefix) :])
    return tuple(dict.fromkeys(hosts))


def _looks_like_gate_stub(hit: CandidateHit) -> bool:
    return (
        bool(hit.description) and len(hit.description) < 400 and posting.is_gated(hit.description)
    )


def resolve_hit(
    hit: CandidateHit | Mapping[str, Any],
    *,
    sources: Mapping[str, Mapping] | None = None,
    boards_map: Mapping[str, Source] | None = None,
    listings: object | None = None,
    fetch_boards: bool = False,
    fetch_page: Callable[[str], str] | None = None,
    blocked_hosts: Collection[str] = (),
) -> tuple[DiscoveredJob | None, str]:
    """Resolve one candidate aggregator hit to a canonical company career-site or ATS-board
    URL via boards.py and sources/. Returns (DiscoveredJob, '') or (None, reason)."""
    cand = _as_hit(hit, "")
    if not cand.title or not cand.company:
        return None, "missing company or title"
    if _looks_like_gate_stub(cand):
        return None, f"blocked by {posting.gate_reason(cand.description) or 'access gate'}"

    candidates = [
        u
        for u in (cand.canonical_url, cand.apply_url, cand.careers_url, cand.url)
        if isinstance(u, str) and u.strip()
    ]
    if not candidates and not (sources and (fetch_boards or listings is not None)):
        return None, "missing URL"

    resolved: boards.Resolution | None = None
    for candidate_url in candidates:
        unwrapped = posting.unwrap_redirect(candidate_url.strip())
        if not unwrapped or is_job_board(unwrapped):
            continue
        resolved = boards.resolve_url(
            unwrapped,
            company=cand.company,
            title=cand.title,
            location_text=cand.location,
            sources=sources,
            boards=boards_map,
            listings=listings,
            fetch_boards=fetch_boards,
            blocked_hosts=blocked_hosts,
        )
        if resolved is not None:
            break

    if resolved is None and sources and (fetch_boards or listings is not None):
        resolved = boards.resolve_url(
            "",
            company=cand.company,
            title=cand.title,
            location_text=cand.location,
            sources=sources,
            boards=boards_map,
            listings=listings,
            fetch_boards=fetch_boards,
            blocked_hosts=blocked_hosts,
        )

    if resolved is None and fetch_page is not None and candidates:
        page_target = cand.url.strip() or candidates[-1]
        resolved = boards.resolve_url(
            page_target,
            company=cand.company,
            title=cand.title,
            location_text=cand.location,
            sources=sources,
            boards=boards_map,
            listings=listings,
            fetch_boards=fetch_boards,
            fetch_page=fetch_page,
            blocked_hosts=blocked_hosts,
        )

    if resolved is None:
        if cand.aggregator or any(is_job_board(u) for u in candidates):
            return None, "unresolved aggregator-only URL"
        return None, "unresolvable URL"

    if is_job_board(resolved.url):
        return None, "unresolved aggregator-only URL"

    matched = resolved.matched
    job = Job(
        company=cand.company,
        title=matched.title if matched and matched.title else cand.title,
        url=resolved.url,
        location=matched.location if matched and matched.location else cand.location,
        description=(matched.description if matched and matched.description else cand.description),
        source=resolved.source,
        job_id=resolved.job_id,
        workplace=matched.workplace if matched and matched.workplace else cand.workplace,
        extra_locations=list(matched.extra_locations) if matched else [],
        countries=list(matched.countries) if matched else [],
        pays=list(matched.pays) if matched else [],
        reason=f"discovered via {cand.aggregator or 'aggregator'} ({resolved.kind})",
    )
    return (
        DiscoveredJob(
            job=job,
            aggregator=cand.aggregator,
            aggregator_url=cand.url,
            canonical_url=resolved.url,
            resolution=resolved.kind,
            board_entry=dict(resolved.entry),
            listed=matched is not None,
        ),
        "",
    )


def _passes_filters(
    job: Job,
    prefs: Prefs | None,
    target: match.Target | None,
    query: SearchQuery,
) -> str:
    level = target.level if target is not None else query.level
    if level and (reason := match.excluded_level(job.title, level)):
        return f"excluded level ({reason})"
    if prefs is not None:
        verdict = location.judge(
            [job.location, *job.extra_locations],
            prefs,
            job.workplace,
            tuple(job.countries),
        )
        if not verdict.keep:
            return verdict.reason
    if target is not None:
        return qualify.unmet(job.description, target.level, target.degree)
    return ""


def discover(
    query: SearchQuery | None = None,
    *,
    prefs: Prefs | None = None,
    answers: Mapping[str, object] | None = None,
    adapters: Sequence[AggregatorAdapter] | None = None,
    sources: Mapping[str, Mapping] | None = None,
    boards_map: Mapping[str, Source] | None = None,
    listings: object | None = None,
    fetch_boards: bool = True,
    fetch_page: Callable[[str], str] | None = _DEFAULT_PAGE_FETCH,
    target: match.Target | None = None,
    filter_prefs: bool = False,
    extra_queries: Sequence[str] = (),
    ai: object | None = None,
    max_ai_lookups: int = MAX_AI_LOOKUPS,
) -> DiscoveryResult:
    """Search pluggable public aggregator adapters and resolve hits to canonical URLs.

    Unresolved aggregator-only hits are discarded cleanly and recorded in ``result.discarded``,
    and so are resolved ones whose link doesn't open their posting (``link_check``).
    ai: the backend (``run(prompt, web=, task=)``) asked for the board of a hit's company
    when nothing else resolves it (see the module docstring); None asks no AI.
    """
    if query is None:
        active_query = build_query(prefs=prefs, answers=answers, extra_queries=extra_queries)
    elif extra_queries:
        active_query = SearchQuery(
            keywords=_dedupe_texts((*query.keywords, *extra_queries)),
            location=query.location,
            remote=query.remote,
            workplace=query.workplace,
            level=query.level,
            fields=query.fields,
            countries=query.countries,
        )
    else:
        active_query = query
    active_adapters = list(default_adapters() if adapters is None else adapters)
    board_cache: object = {} if (listings is None and fetch_boards) else listings
    page_cache: dict[str, str] = {}
    if fetch_page is _DEFAULT_PAGE_FETCH:

        def page_fetcher(u: str) -> str:
            if u not in page_cache:
                try:
                    page_cache[u] = http.get_text(u)
                except Exception:  # noqa: BLE001 - failed page fetch leaves hit unresolved
                    page_cache[u] = ""
            return page_cache[u]

    else:
        page_fetcher = fetch_page

    result = DiscoveryResult()
    found: list[tuple[CandidateHit, DiscoveredJob]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    reg = boards.registry() if boards_map is None else boards_map
    ai_sources: dict[str, dict] = {}  # boards the AI found this run, by company
    asked: set[str] = set()

    def ask_ai(hit: CandidateHit) -> bool:
        """Ask the AI for the board of hit's company, once per company: whether it found one."""
        key = norm(hit.company)
        if ai is None or not key or key in asked or len(asked) >= max_ai_lookups:
            return False
        asked.add(key)
        try:
            answer = llm.find_board(hit.company, boards.board_settings(reg), ai)
            entry, note = boards.check(answer, reg)
        except llm.AISetupRequired:
            raise
        except (llm.LLMError, boards.BoardError) as e:
            result.ai_lookups.append((hit.company, f"failed: {e}"))
            return False
        if entry is None:
            result.ai_lookups.append(
                (hit.company, "no board found" + (f": {note}" if note else ""))
            )
            return False
        ai_sources[hit.company] = entry
        result.ai_lookups.append((hit.company, f"found its {entry['source']} board"))
        return True

    for adapter in active_adapters:
        name = getattr(adapter, "name", type(adapter).__name__)
        adapter_hosts = _adapter_hosts(adapter)
        try:
            raw_hits = adapter.search(active_query)
        except Exception as e:  # noqa: BLE001 - one failing adapter does not stop discovery
            result.errors.append((name, str(e) or type(e).__name__))
            continue
        # Part of a search may fail and the rest still have hits.
        result.errors.extend((name, str(e)) for e in getattr(adapter, "errors", None) or ())

        for raw in raw_hits:
            result.fetched += 1
            hit = _as_hit(raw, name)
            resolved, reason = resolve_hit(
                hit,
                sources=sources,
                boards_map=boards_map,
                listings=board_cache,
                fetch_boards=fetch_boards,
                fetch_page=page_fetcher,
                blocked_hosts=adapter_hosts,
            )
            if (
                resolved is None
                and hit.company
                and reason not in ("missing company or title",)
                and not reason.startswith("blocked by")
            ):
                if norm(hit.company) in {norm(c) for c in ai_sources} or ask_ai(hit):
                    resolved, reason = resolve_hit(
                        hit,
                        sources={**dict(sources or {}), **ai_sources},
                        boards_map=boards_map,
                        listings=board_cache,
                        fetch_boards=fetch_boards,
                        fetch_page=page_fetcher,
                        blocked_hosts=adapter_hosts,
                    )
            if resolved is None:
                result.discarded.append((hit, reason))
                continue
            if filter_prefs:
                if drop_reason := _passes_filters(resolved.job, prefs, target, active_query):
                    result.discarded.append((hit, drop_reason))
                    continue
            dedupe_key = (
                resolved.canonical_url,
                norm(resolved.job.company),
                norm(resolved.job.title),
            )
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            found.append((hit, resolved))

    with ThreadPoolExecutor(8) as pool:
        problems = list(pool.map(lambda f: link_check.problem(f[1].job, listed=f[1].listed), found))
    for (hit, resolved), problem in zip(found, problems, strict=True):
        if problem:
            result.discarded.append((hit, problem))
        else:
            result.discovered.append(resolved)
    return result
