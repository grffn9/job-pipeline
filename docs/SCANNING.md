# Scanning

How `scan` decides, per company:

1. **Fetch** every posting from the company's public job-board API (Greenhouse, Lever, Ashby,
   Workday, SmartRecruiters, Workable, Eightfold, Oracle Recruiting Cloud, Amazon, IBM, Phenom, Google, Apple, Meta, Microsoft). Big boards are
   searched with AI/ML keywords instead of listed in full. Companies with no public API
   (L3Harris, Bloomberg, …) are browsed by an AI agent (`source: llm`). Workplace (remote,
   hybrid, onsite), countries and pay come from the board's own fields when it has them.
2. **Prefilter** titles with broad regexes (AI/ML/FDE terms; drops senior, staff, lead,
   manager, intern and co-op titles). At AI-native companies every engineering title passes.
   "Member of Technical Staff" is a title used at every level, so its "Staff" doesn't count as
   one: "Senior Member of Technical Staff" is still dropped.
3. **Filter by location** (only with a [prefs file](PREFERENCES.md#preferences-prefsyaml)): a posting is
   dropped only on positive evidence that none of its places suit you, for example every place
   is outside `filters.countries`. An unknown place always keeps it. A Workday "3 Locations" is
   looked up first and judged again once the real places are known.
   **Minimum qualifications** are checked here too, from the posting's full text, against the
   level and degree you gave (the setup survey's, else `experience_level` and `degree` in
   prefs.yaml). A job is dropped when it needs a master's or doctorate above your degree, or
   asks for more than 3 years of experience at entry level (5 at mid level). Preferred
   qualifications never count, and a degree that experience may replace ("PhD or equivalent
   experience") doesn't either. The report gives the reason: `needs a master's degree`,
   `needs a doctorate` or `asks for more years of experience`. Jobs already in the database
   and those you add yourself aren't checked.
4. **Merge duplicates.** Postings with the same title become one job with extra locations,
   kept by the posting with the best location (so its link and pay match where it ranks); a
   posting dropped after its lookup never takes the others with it.
   Case, accents and punctuation make no difference to a title, in any script, here or in
   matching your survey's titles, but C, C++ and C# are different words.
   Near-duplicates (the same role with a level, place or team suffix, such as
   "ML Engineer II - NYC" and "ML Engineer - Boston") become one job too: the member with the
   best location wins, then the lowest level, then the first listed, and the others are kept as
   its variants. Only these jobs go on to the LLM, so merging never adds LLM calls.
5. **Classify** them with an LLM (`--llm auto` by default: see [AI models](#ai-models)): is it
   really a target role, what level (entry/mid kept), which category.
6. **Check each match's link** by opening it, and leave the job out when the link doesn't open
   its posting. A 200 isn't enough, since most sites send a dead link to their search page: the
   page must name the job in its title or main heading. Left out, with the reason in the
   report: `link leads nowhere`, `link opens another page`, `posting has closed` and
   `link couldn't be checked`. A page that can't be read (it rate-limits the scan, or needs
   JavaScript) counts against a job only when an AI found it; one its own job board just listed
   stays, as long as its link still points at that posting. When several postings were merged,
   the next one with a working link takes a dead one's place. Online discovery checks the jobs
   it finds the same way. A Workday or Apple posting whose text the scan just read isn't opened again.
   Links of jobs already in the database, and of those you add yourself,
   aren't checked.
7. **Enrich** matches: required documents and essays from the job board's application form
   where it exposes one (Greenhouse, Ashby, Workable, Lever), otherwise documents guessed from
   the description; pay from the board's own data (Greenhouse's detail call, Ashby, Lever),
   otherwise from the description; the deadline only when the posting
   states one; the security-clearance requirement (rules first, the LLM only where the rules
   can't tell). With `filters.active_clearance: true`, jobs that need an active clearance at
   start are dropped.
   **Fit** is judged first, with the AI on and your experiences in the setup survey (or, with
   none, the resume you uploaded there): the `fit` task of `--llm auto` checks each match's
   minimum qualifications against them and rates your chance of an interview 1-5. A job rated 1
   (it misses most of them) is left out (`too far from your experience` in the report), and
   nothing more is asked of the AI about it. A 2 is kept, and the `fit` rank key puts it last. One already in the database stays and gets the score, so it sorts low. After
   you change your experiences, a rescan rates the jobs it finds again.
8. **Rank and save** to the job database in your prefs' rank order. A posting already there
   (same URL, a known variant, same title, or a near-duplicate title) is folded into its row
   instead of added again. The company is ticked in `companies.md` so the next run skips it.

Workday sites answer some requests with HTTP 429 and a browser check, often at random. The scan
never tries to pass that check: Workday refuses requests per data center (the `wd5` in a site's
address), so it asks all the companies in one together at most once every 3 seconds, and tries
a refused request again after 3 seconds, waiting longer (up to a minute) only while the refusals
come in a row. After six for one request it stops trying the site, but for one request a minute,
until the site answers again; the next company in that data center waits out the pause first. A
board of 200 postings or fewer is listed once rather than searched for each title. When a site stops
answering part way through its list, the postings already listed are kept and the scan is marked
partial. A large Workday company can take several minutes. A server's address is refused far more
often than a home connection's, so a scan from a server can still fail on these sites. Microsoft's job API is asked the same way, once every 4 seconds; while it
refuses, a posting's text comes from its own page instead, which leaves out the headings, so only
the first minimum qualification there counts against you.
Its list keeps some postings after they close: one whose text can't be read is saved only if its page
names the job.

Meta's site lists its postings by id alone, so each posting's page has to be read to know its
title. What a scan reads is kept in `runs/postings/meta.json`, shared by every account
(`JOB_PIPELINE_POSTINGS`), and later scans read only the new ones, plus up to 100 a scan that were
last read over 14 days ago. The first scan takes about 20 minutes, and one that is stopped carries
on where it was. When a few pages can't be read, the company's result says it is partial and it
isn't ticked; a refusal, a login page or a changed site fails the scan of that company.

## AI models

`--llm auto`, the default, works like [model-switchboard](https://github.com/grffn9/model-switchboard):
each AI task (classify, enrich, rate your fit and the mission fit, judge an employer's job security, read a pasted posting, suggest job titles
or companies, draft commute tiers, browse a careers site) goes to the best model that can run here, and to the next
best if that one fails. [`ai_models.yaml`](../src/job_pipeline/ai_models.yaml) lists the models with
a 0-10 skill per task, their price and whether they can search the web. A model can run when its
CLI is installed or its key is set:

| Key in `.env` | Models | Web search |
|---|---|---|
| `ANTHROPIC_API_KEY` | Claude Opus, Sonnet and Haiku | yes |
| `GEMINI_API_KEY` | Gemini 4 Hydrogen (free tier) | no |
| `OPENAI_API_KEY` | GPT-6.1 Terra and GPT-6 Luna | no |
| `DEEPSEEK_API_KEY` | DeepSeek Chat | no |
| `GROQ_API_KEY` | GPT-OSS 120B on Groq | no |
| `XAI_API_KEY` | Grok Fast | no |
| `MISTRAL_API_KEY` | Mistral Large and Small | no |
| `OPENROUTER_API_KEY` | the decision models below (they pick, never answer) | - |

With `OPENROUTER_API_KEY` set, a decision model picks the model for each call from the eight
best scores, as in model-switchboard: [TypeSafe Jev](https://openrouter.ai/docs/guides/community/jev)
first, then Microsoft-Decision-1.1, on OpenRouter's Decisions API (about 150 ms and $0.00006 a
decision). It reads the task, how long the prompt is and an excerpt of it (never a pasted
posting), and each candidate's cost and skill, on OpenRouter providers that don't keep data. Its
pick runs first and the rest stay fallbacks; if no decision model answers, the best score runs.
For an account that switched to OpenRouter, it picks only among OpenRouter's models while one of
them can take the task; the other providers stay fallbacks. For an account that switched to any
other AI provider, no decision model runs, even with OpenRouter still connected: nothing is sent
or billed there for a decision, and the best score runs, from the provider switched to while one
of its models can take the task.
Set `router.decisionBackends: []` in your own model list to route on scores alone.

**Limits.** When a provider answers with a rate or usage limit (or an account out of credit),
that account is paused until the reset time it gives (not at all when that has already passed),
or for an hour when it gives none, and the task moves to another account. A shorter limit hit
during a longer pause doesn't shorten it. A limit hit while
searching the web pauses only that account's web searches, since search can have its own
quota (the Gemini API's free tier, for one); its plain calls keep running. Budgets are caps you choose per account in `ai_models.yaml`: the bundled list
caps the Claude API at $20 and OpenRouter at $20 per rolling 30 days, counted from the tokens and
web searches job-pipeline's own calls use, failed calls that report them included, or from the
cost OpenRouter says it billed (not spend from other apps). An account at its cap is
skipped until the window rolls on. Pauses and spend go in one ledger every run on the machine
shares, the ui and the scans it starts included: `runs/ai-usage.jsonl`, or
`JOB_PIPELINE_AI_LEDGER`. It holds numbers only, never a prompt. `job-pipeline models` lists each
model, whether it can run here and why not, and each account's spend against its budgets.

Tasks that search the web (company suggestions, commute tiers, careers sites) need a model with
web search. A task no model here can do says which key to set or CLI to install. A rate limit
moves the task on to the next model; other failures stop it after three fallbacks. Use your own
list with `JOB_PIPELINE_AI_MODELS=path/to/models.yaml`, or pass an explicit chain such as
`--llm copilot,claude` to use only those CLIs in that order.

A signed-in Claude Code runs on its account's default model. Set `JOB_PIPELINE_CLAUDE_MODEL` (such
as `opus`) to run its `--llm auto` tasks on another: without it, a model saved in Claude Code's own
settings or `ANTHROPIC_MODEL` applies only to the tasks that search the web.
