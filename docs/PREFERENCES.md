# Preferences (prefs.yaml)

Optional. Without a prefs file nothing is filtered and jobs rank FDE first. The file is
`--prefs PATH` (relative to the current folder), else `JOB_PIPELINE_PREFS` (relative to the
project), else `prefs.yaml` in the project; a file named by `--prefs` or `JOB_PIPELINE_PREFS` must
exist. A mistyped key, or a place not written as `City, ST`, is an error that names the problem.

```yaml
home: Burlington, VT
commute:                   # drive-time tiers, best first; each place in one tier only
  A:
    - Burlington, VT
    - South Burlington, VT
  B: ['Montpelier, VT']
  C: ['Plattsburgh, NY']
hybrid_only: [C]           # tiers that count only when the job is hybrid or remote
remote_from: [US]          # countries a remote job may be based in (empty: anywhere)
filters:
  countries: [US]          # drop jobs with no place in these countries (empty: no filter)
  active_clearance: true   # drop jobs that need an active security clearance at start
  workplace: [remote, hybrid]   # drop jobs known to be only other ways of working (empty: no filter)
rank: [location, fde, comp, effort]   # default: [fde]
titles: [Research Engineer, AI Engineer]   # job titles you want, most wanted first (for `title`)
experience_level: entry    # internship, entry, mid, senior, lead or any
degree: B.S.               # your highest degree: jobs that need a higher one are dropped
company_types: [startup, midsize, large]   # kinds of company you want, most first (for `size`)
employer_types: {Acme AI: startup, Fidelity: large}   # each employer's kind of company
comp_band: 10000           # pay in the same $10K band counts as equal
mission: climate and clean energy; public health   # causes the mission rank key judges against
apply:                     # prompts `job-pipeline apply` runs, by name (these are the defaults)
  resume_prompt: tailor-resume
  letter_prompt: cover-letter
```

Quote each place in a `[ ]` list, or put one per line: YAML splits `[Burlington, VT]` at the
comma.

`filters.workplace` lists the ways of working you want: any of `remote`, `hybrid` and `onsite`
(`on-site` and `in office` work too). A job's workplace is known when its board says so or its
location does ("Remote - US", "Hybrid - Boston, MA", "Boston, MA (On-site)", "Non-Remote,
Boston, MA", which counts as onsite); the board's field wins, and a place marked both hybrid
and onsite counts as hybrid. A job is dropped only when every one of its places is known and
none is one you want; a job whose workplace isn't known is kept.

`rank` orders jobs by each key in turn, then by company, title and id:

- `location`: remote first, then the commute tiers in order (a hybrid-only tier counts only
  when the job is hybrid; onsite it comes after unknown places), then unknown places, then
  anywhere else. A job's best place counts, its variants' places included.
- `fde`: category order (FDE, Applied AI/ML, AI Engineer, ML Engineer, AI Automation, Similar).
  With `titles` (the setup survey's job titles), jobs classified as one of them come first, in
  the titles' order, ahead of those categories.
- `comp`: higher base pay first, compared in `comp_band` steps; unknown or non-USD pay last.
  When a posting lists several ranges, the one for its best place counts, else the lowest.
- `effort`: less work to apply first. A cover letter or writing sample costs 2; a transcript,
  references or portfolio 1; each required essay on the application form 1 (at most 4 in
  all); a Workday form 2; an Oracle, Amazon, IBM or unseen (`llm` or `add`) form 1. Essays are counted
  only where the form was read: required long-text answers and short ones that ask for prose
  ("Why us?", "Describe a project"), plus take-home submissions. Names, links, yes/no and
  logistics questions don't count.
- `benefits`: postings that list more kinds of benefit first: a retirement plan (401(k),
  403(b), pension), health coverage (medical, dental, vision) and paid time off (PTO, paid
  holidays, parental leave), one point each. A benefit it says it doesn't offer ("does not
  include health insurance") doesn't count. A posting that lists none usually just doesn't
  say, so it ranks in the middle, with the postings that list two kinds, not last.
- `culture`: postings that show a better team and culture first. Postings rarely say anything
  concrete about it, so the AI reads each description while it enriches a scan (or reads a
  posting for `add`): good signs (mentorship or an onboarding plan, how the team works
  together, a sustainable pace, inclusion backed by specifics), ordinary or mixed, or warning
  signs ("work hard, play hard", "like a family", always on call, long hours). A scanned
  or added posting that says nothing takes its company's score instead: only when a job
  needs it, the AI reads the company's own careers and about pages on the same scale (the
  `company_culture` task; never review sites). That score is kept with the company, in the
  survey's `companies.json` (a scan without `--survey`: `companies.json` in the runs folder),
  and reused for 30 days before the AI reads the pages again; an AI answer that failed or
  couldn't be read is never kept, so the next scan asks again. The posting's own score
  always wins. A job with no signal from either, or one scanned with the AI off
  (`--llm none`), has no culture signal and ranks with the ordinary ones, not last.
- `growth`: postings that list more career-growth signals first: mentorship (a mentorship
  program, a dedicated mentor), a learning budget (learning or conference stipend, tuition
  reimbursement), an early-career program (new grad, rotational, residency, apprenticeship) and
  a career ladder (career path, promotion cycles), one point each. Mentoring others,
  "growth-stage company", a growth team or something it says it lacks ("no mentorship program")
  don't count. A posting that lists none ranks in the
  middle (between 2 and 3 points), not last.
- `fit`: jobs your experience is likeliest to get you an interview for first, as the AI rated
  them 1-5 ([Scanning](SCANNING.md), Enrich). A job not rated (no AI, no survey experiences or
  resume, or added from the page) ranks as a 3, not last.
- `mission`: jobs whose company and work best fit the causes in `mission` first. While
  scanning (and for a job you add yourself), an AI (the `mission` task of `--llm auto`) rates each match 1-5: 5 serves those
  causes directly, 3 is neutral or unrelated, 1 works against them. A job with no rating (no
  `mission` text, `--llm none`, or an AI that couldn't answer) ranks as neutral (3), not last.
- `balance`: postings that lean toward work-life balance first: a point for each of flexible
  hours or schedules, no on-call, a four-day (or 32-hour) week and stated core hours, less a
  point for each of an on-call rotation, required travel (including "up to N%" or "willing to
  travel") and "fast-paced", "long hours" or "nights and weekends" wording. What it denies ("no long hours", "does not offer flexible
  hours") is no point either way. A posting that says
  nothing either way (or as much each way) scores 0 and ranks between those leaning for and
  against, not last. Remote and hybrid work don't count here: `location` already ranks them.
- `stability`: stable jobs first and temporary ones last. A contract, temporary, fixed-term or
  seasonal role (in its title or posting) is temporary; a contract the employer won, contract workers the role
  manages, or a product about contracts is not. A permanent or tenure-track role, a
  civil service post, or an employer whose name marks it as public (a university or college, a
  city, state or government department, a national laboratory) is stable; a temporary role at
  one is still temporary. When a posting says neither, an employer whose kind in
  `employer_types` is `public` counts as stable, even with `--llm none`. For any other, when
  the AI is on, an AI (the `stability` task of `--llm auto`, once per company per scan) judges
  the employer from what is widely known about it, with its kind in `employer_types`, if it
  has one, as a hint: stable for a large or long-established company or a public employer with no
  recent large layoffs, temporary-like (`-1`) for an early-stage startup, recent layoffs or
  financial trouble. That judgement is kept with the company, beside its culture score in
  `companies.json`, and reused for 30 days before the AI is asked again; an unknown or failed
  answer is asked again next scan. A posting's own signal always wins. Postings with no signal
  either way (with `--llm none`, all but a `public` employer's) rank in the middle, not last.
- `title`: jobs whose title fits a higher entry in `titles` first, then jobs that fit none. A
  job fits the title the AI classifier matched it to (its category, when scanned for your
  survey's titles) and the first title whose every word is in the posting's title, in any
  order ("Engineer, Machine Learning" fits Machine Learning Engineer), whichever you want
  more. With no `titles`, every job ties and the next key decides.
- `size`: jobs at the kind of company you want more first, in the order of `company_types`
  (any of `large`, `midsize`, `growth` for scale-ups, `startup`, `small` and `public` for
  government, nonprofits and universities). `employer_types` gives each employer's kind; the
  survey fills both from your company types and the kind the AI drafted each company as. A
  company of a kind left out of `company_types` ranks last; one with no kind (a company you
  typed in) ranks in the middle, not last. With no `company_types`, every job ties.

Changing prefs re-orders `list` and `export` straight away, without a rescan. Filters apply
while scanning and never remove stored jobs. After changing filters, `scan --rescan` refreshes
stored jobs' pay/workplace/clearance/benefits/culture/growth/mission/balance/stability (filling in
the ones a row
doesn't have yet; culture, mission and the employer's job security only with the AI on). When it
reads a job's own posting in full, it also corrects a stored balance or stability score the
posting no longer supports, clearing it if there is no signal now. A posting that says nothing of
job security never clears what was judged of the employer, and a score saved before job-pipeline
kept where it came from is cleared only once the employer is judged again. A score you corrected,
or one on a job you have started on, stays. After
you change `mission`, it also rates stored jobs again against the new causes: each rating
remembers the causes it was judged against (spacing and case aside), so one against the same
causes is kept. Jobs a scan no longer finds are rated again without one: the page does it in the
background once you save the causes question, and after a change to `prefs.yaml` itself
`job-pipeline rerate-mission` does (`--account` for a ui account). Both read the posting `add`
saved for a job, and go by the company and title for the others, whose postings aren't kept, until
a rescan reads them. Clearing `mission` leaves stored ratings as they are, and a rating you
corrected, or one on a job you have started on, is never replaced.

`prefs build-commute --home "City, ST"` has a web-browsing LLM (`--llm auto`, or copilot or claude) look up the
towns within about 35 (A), 35-60 (B) and 60-90 (C) minutes' weekday drive, and writes `home`
and `commute` into the prefs file, keeping every other key and its comments. The tiers are written
best first even when the table there was in another order, each keeping the comments above it. It refuses to
replace an existing commute table unless you pass `--force`, and writes nothing when the
answer doesn't validate. Check the tiers by hand afterwards.
