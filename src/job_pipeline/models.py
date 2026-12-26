from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from .comp import Pay

# Lower number = higher priority. Forward-deployed roles come first.
CATEGORIES = {
    "FDE": 0,
    "Applied AI/ML": 1,
    "AI Engineer": 2,
    "ML Engineer": 3,
    "AI Automation": 4,
    "Similar": 5,
}


def category_priority(category: str, titles: Sequence[str] = ()) -> int:
    """Lower is better: a category naming one of the setup survey's job titles (titles, most
    wanted first; any case) ranks in their order, then the AI categories in CATEGORIES order
    ("Similar" last of them), then anything else. No titles: just CATEGORIES order."""
    want = " ".join(str(category or "").split()).lower()
    for i, title in enumerate(titles):
        if want and " ".join(str(title).split()).lower() == want:
            return i
    return len(titles) + CATEGORIES.get(category or "", len(CATEGORIES))


# Where an application stands, in the order it usually moves. "ready": `job-pipeline apply` built
# its application packet (tailored resume and cover letter) and it waits for you to submit it.
STATUSES = ("new", "ready", "applied", "interviewing", "offer", "rejected")


@dataclass
class Company:
    name: str
    category: str = ""
    checked: bool = False
    source: str = ""
    params: dict = field(default_factory=dict)
    ai_native: bool = False


@dataclass
class Job:
    company: str
    title: str
    url: str
    location: str = ""
    description: str = ""
    summary_only: bool = False  # description is a summary, not the posting's full text
    text_read: bool = False  # a scan scored the job from the posting's full text (scan._fill)
    source: str = ""
    job_id: str = ""
    deadline: str = ""  # ISO date (YYYY-MM-DD) or ""
    materials: list[str] = field(default_factory=list)
    # Set when the board's application form was read: materials then come from the form and
    # essays counts its required written answers (forms.summarize).
    form_read: bool = False
    essays: int = 0
    category: str = ""
    level: str = ""
    reason: str = ""
    extra_locations: list[str] = field(default_factory=list)
    # From the job board's own fields when it has them: remote | hybrid | onsite | "".
    workplace: str = ""
    countries: list[str] = field(default_factory=list)  # ISO2 codes the board states
    pays: list[Pay] = field(default_factory=list)  # every pay range found
    pay: Pay | None = None  # the one that counts for ranking (comp.choose)
    clearance: str = ""  # active | obtainable | none | unclear (match.clearance_status)
    benefits: int = 0  # kinds of benefit the posting lists, 0-3 (benefits.score); 0 = no signal
    culture: int = 0  # what the posting shows of its team and culture, 0-3 (culture.read, by AI)
    growth: int = 0  # kinds of career-growth signal it lists, 0-4 (growth.score); 0 = no signal
    # How well the company and the work fit the person's causes (prefs mission), 1-5 as the AI
    # judged it (llm.rate_mission); 0 = no signal (no causes, no AI, or it couldn't say).
    mission: int = 0
    # The causes that score was rated against, as llm.causes_key ("" = unknown or unrated), so
    # a rescan after the causes change rates the stored job again (db._merge).
    mission_causes: str = ""
    # How likely the person's experience is to get them an interview, 1-5 as the AI judged it
    # (llm.rate_fit, on fit.py's scale); 0 = not rated (no AI, or no experience to judge by).
    fit: int = 0
    fit_profile: str = ""  # the background that was rated against, as llm.fit_key
    balance: int = 0  # signals for minus against work-life balance (balance.score); 0 = none
    stability: int = 0  # 1 stable, -1 temporary, 0 no signal (stability.score)
    # Where that signal came from: stability.POSTING or EMPLOYER, "" = neither gave an answer.
    # EMPLOYER with no signal is an answer too: the employer was judged, as unknown.
    stability_from: str = ""
    # Near-duplicate postings folded into this one: {"title", "url", "location"} each.
    variants: list[dict] = field(default_factory=list)

    @property
    def priority(self) -> int:
        return category_priority(self.category)

    def key(self) -> str:
        return self.job_id or self.url
