# Job-Search Autopilot

`app/autopilot/` is the product layer on top of Sprints 3–12. It turns the
existing engines into one command that **finds jobs, decides which ones fit,
writes a tailored resume and cover letter for each, and applies**.

```
company boards + board searches ──► discover ──► filter + dedupe ──► score & decide ──► top N
 (Greenhouse, Lever, Ashby, Workable,   Sprint 7     Sprint 11 +          Sprint 9          (cap)
  Workday, SmartRecruiters; LinkedIn,                crossboard.py                            │
  Naukri, Foundit, Unstop, JSearch, Adzuna)                                                   │
                                                                                ▼
          ledger ◄── dry_run / review / submit ◄── save MD/HTML/PDF ◄── resume + cover letter
       (never twice)        Sprint 10 browser          documents.py          Sprint 3/5/6/9
```

## Quick start

```bash
poetry install
poetry run playwright install chromium     # browser for applying + PDF rendering
cp .env.example .env                        # set ANTHROPIC_API_KEY for tailored wording

poetry run python -m app.autopilot init     # creates config/autohire.yaml + config/profile.yaml
# edit config/profile.yaml   -> your real experience, skills, contact details
# edit config/autohire.yaml  -> companies to watch, filters, form answers

poetry run python -m app.autopilot preview          # what matches, with scores; changes nothing
poetry run python -m app.autopilot run --once       # one pass in the configured mode
poetry run python -m app.autopilot history          # everything processed so far
poetry run python -m app.autopilot run              # keep going every polling_interval_minutes
```

No database is needed: your profile is a YAML file, and progress is kept in
JSON-Lines files under `data/autopilot/`. `config/` and `data/autopilot/`
are git-ignored because they contain personal data.

## Modes: start safe, then automate

| Mode | Browser | What happens to an approved job |
|---|---|---|
| `dry_run` (default) | none | Resume + cover letter written to `data/autopilot/applications/<company>_<id>/`. Nothing is sent. |
| `review` | visible | The form is opened and pre-filled with your details and documents. **You** check it, answer anything left, and click Submit. The autopilot notices the confirmation page and records it as submitted. |
| `submit` | headless | Filled, uploaded, and submitted automatically. A screenshot is saved on any failure. |

Recommended path: `dry_run` until you like the documents, then `review` for
a while, and `submit` only once review mode fills a given company's forms
correctly. `--mode review` on the command line overrides the config file
for one invocation.

Dry runs use their own ledger (`dry_run_history.jsonl`), so rehearsing never
blocks a later real application to the same job.

## Choosing companies

Each entry under `companies:` is one public job board:

| provider | board URL | auto-apply |
|---|---|---|
| `greenhouse` | `boards.greenhouse.io/<token>` | yes |
| `lever` | `jobs.lever.co/<token>` | yes |
| `ashby` | `jobs.ashbyhq.com/<token>` | yes |
| `workable` | `apply.workable.com/<token>` | no — prepared and listed for manual apply |
| `smartrecruiters` | `jobs.smartrecruiters.com/<token>` | depends on browser-portal support |
| `workday` | no token: set `url:` to the career-site URL, e.g. `https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite` | depends on browser-portal support |

```yaml
companies:
  - provider: workday
    url: https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite
    company_name: NVIDIA            # optional; otherwise read from the posting
    options: {fetch_details: true}  # optional; false = list only, no per-job detail call
  - provider: smartrecruiters
    board_token: Visa
```

Find a token by opening a company's careers page and following the
"view jobs" link. Greenhouse postings that point at a company's own domain
are automatically redirected to the hosted Greenhouse form.

## Searching job boards

`searches:` runs keyword searches across whole job boards. Every keyword is
searched in every location; each entry is capped by `limit` (jobs) and
`max_pages` (result pages per keyword/location pair), with
`page_delay_seconds` (default 1.5 s) between requests. A board that answers
with an error, a block (HTTP 403/429/999), a captcha or login page, or a
payload it cannot parse is logged and skipped for that run; the other boards
still run. No board is logged in to, and no account is used.

```yaml
searches:
  - board: linkedin           # linkedin | naukri | foundit | unstop | jsearch | adzuna
    keywords: [python developer, backend engineer]
    locations: [Bengaluru, India]
    limit: 25
    max_pages: 2
    page_delay_seconds: 1.5
    options: {f_TPR: r604800}  # board-specific, see below
```

| board | How it is read | Key needed | `options` |
|---|---|---|---|
| `linkedin` | LinkedIn's public, logged-out job search (`/jobs-guest/jobs/api/seeMoreJobPostings/search`) plus one guest detail call per job for the description and the apply route | none | `fetch_details`, `max_details`, `f_TPR` (`r86400` = 24 h, `r604800` = week), `f_WT` (1 onsite, 2 remote, 3 hybrid), `f_AL` (Easy Apply only), `f_E`, `f_JT`, `geoId` |
| `naukri` | naukri.com's search JSON (`/jobapi/v3/search`, headers `appid: 109`, `systemid: Naukri`) | none | `experience`, `jobAge`, `wfhType`, `results_per_page` |
| `foundit` | foundit.in's search JSON (`/middleware/jobsearch`) | none | `experienceRanges`, `results_per_page`, `site` |
| `unstop` | Unstop's public opportunity search (`/api/public/opportunity/search-result?opportunity=jobs`); keywords only, no location filter | none | `per_page`, `oppstatus`, `quickApply` |
| `jsearch` | JSearch on RapidAPI (Google for Jobs). Returns postings published on **Indeed, Glassdoor**, ZipRecruiter, LinkedIn and company career sites; each job's board comes from its publisher | `JSEARCH_API_KEY` | `country`, `date_posted`, `remote_jobs_only`, `employment_types`, `job_requirements`, `language` |
| `adzuna` | Adzuna's official search API | `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | `country` (default `in`), `results_per_page`, `max_days_old`, `sort_by`, `salary_min`, `full_time`, `permanent` |

**Indeed and Glassdoor are only read through JSearch.** Both sit behind
Cloudflare, so there is no direct scraper for them; without
`JSEARCH_API_KEY` in `.env` they are not searched at all (a warning is
logged). The same applies to Adzuna without its two keys.

Every discovered job carries `metadata.board` (the board it was listed on:
`linkedin`, `naukri`, `foundit`, `unstop`, `indeed`, `glassdoor`,
`ziprecruiter`, `adzuna`, `workday`, `smartrecruiters`, `greenhouse`,
`lever`, `ashby`, `workable`, `company_site` or `other`),
`metadata.apply_url` (the best known application link, e.g. the company's
own page when LinkedIn or Google know it) and `metadata.easy_apply` (true
only when the board flags one-click apply: LinkedIn Easy Apply, Foundit
quick apply, Unstop quick apply).

**One job, many boards.** The same opening often appears on LinkedIn,
Naukri and the company's ATS at once. Within a run, jobs with the same
normalized title and company (ignoring "Pvt Ltd", "Inc" and punctuation)
are merged into one. The copy kept is, in order: a company ATS / career
site, a copy whose `apply_url` is on the company's own domain, a board
Easy Apply, then the first one found. The other copies are listed in
`metadata.also_on`.

**Verification status.** Greenhouse, Lever, Ashby and Workable were built
against their documented public APIs. The new providers (LinkedIn, Naukri,
Foundit, Unstop, JSearch, Adzuna, Workday, SmartRecruiters) were written
from the known shapes of those endpoints and **tested only against mocked
responses**. None of them has been checked against the live site from this
codebase. Field names (especially Naukri, Foundit and Unstop, which are the
sites' internal web APIs) may differ or change. Run `preview` with one search
at a time when you first enable a board, and check the log for
"Job board '…' failed" warnings.

Reading these boards is still subject to their terms of service. LinkedIn
in particular rate-limits logged-out traffic hard and forbids automated
access in its terms. Keep `limit` and `max_pages` small and the polling
interval long. Applying through LinkedIn or Indeed accounts is not
automated.

## Auto-apply on job boards (LinkedIn, Naukri, Indeed, Foundit, Workday, company sites)

> **Read this first.** LinkedIn, Naukri, Indeed, Foundit and Glassdoor
> prohibit automated applying in their terms of service, and accounts that
> apply too fast or too often get restricted or banned. You use this at your
> own risk. The defaults are deliberately conservative (review mode, daily
> caps, slow random pauses) and captchas are never solved for you.

Where a job is applied is decided per job from `metadata.board`,
`metadata.apply_url`, `metadata.easy_apply` and the URL host:

| Found on | Applied with | Login |
|---|---|---|
| LinkedIn, Easy Apply | multi-step Easy Apply modal | `connect linkedin` |
| LinkedIn, external apply | the company site (below) | - |
| Naukri | Apply button + chatbot questionnaire | `connect naukri` |
| Indeed | Indeed Apply (company-site jobs handed over) | `connect indeed` |
| Foundit | Apply button + questionnaire | `connect foundit` |
| `*.myworkdayjobs.com` | Workday: account per company, every page | automatic (see below) |
| Greenhouse / Lever / Ashby | their own selectors, then label matching | - |
| any other company site | **generic**: fields found by label / name / placeholder / aria-label | - |

Jobs from the original company-board providers (no `metadata.board`) keep
the old behaviour: Greenhouse/Lever/Ashby only.

### Connect your accounts (no passwords stored)

```bash
python -m app.autopilot connect linkedin     # also: naukri, indeed, foundit, glassdoor
python -m app.autopilot connect workday --url https://acme.wd5.myworkdayjobs.com/...  # optional
python -m app.autopilot sessions             # list; --check verifies each one online
python -m app.autopilot disconnect linkedin  # delete the saved session
```

`connect` opens a **visible** Chromium on the board's login page with a
persistent profile in `data/sessions/<board>/profile/`. You log in yourself
(2FA included); as soon as the page shows you logged in, the cookies are
saved to `data/sessions/<board>/storage_state.json` and the window closes.
Your password never touches this app. If a session has expired when a job
is applied, the job is recorded as `needs_reconnect` (and kept for `retry`)
instead of failing silently: run `connect` again, then `retry`.

Workday has no global login: for each company the autopilot creates a
candidate account (your profile email, or `boards.workday_email`) with a
generated password kept in `data/sessions/workday/accounts.json`, and signs
in with it next time. That file is plain text on your machine; protect it.
If a company requires email verification, the job becomes `needs_reconnect`:
click the link in the email, then `retry`.

### Board modes and safety

```yaml
boards:
  linkedin: {mode: review, daily_cap: 25}   # mode: review | submit
  naukri:   {mode: review, daily_cap: 40}
  indeed:   {mode: review, daily_cap: 25}
  foundit:  {mode: review, daily_cap: 40}
  glassdoor: {daily_cap: 25}
  workday:  {mode: submit}                  # default: follows the global mode
  min_delay_seconds: 2                      # random pause between actions
  max_delay_seconds: 6
  backoff_minutes: 20                       # after a captcha / rate-limit page
  generic_sites: true                       # fill unknown company sites
  ai_answers: true                          # LLM for low-risk free-text questions
  ai_min_confidence: 0.75
  # answers_path: data/autopilot/answers.json
  # sessions_dir: data/sessions
  # workday_email: me@example.com
  connect_timeout_seconds: 300
```

- **Review by default on job boards.** Even with `mode: submit` globally,
  LinkedIn/Naukri/Indeed/Foundit/Glassdoor stop at the final Submit and wait
  for you (visible browser), unless you set that board's `mode: submit`. A
  board mode never goes further than the global mode. On Naukri and Foundit
  the Apply click *is* the submission, so review mode leaves that click to you.
- **One application at a time per board**, with a random 2-6 s pause between
  actions.
- **Daily cap per board** (0 = unlimited). Over the cap, jobs are `deferred`
  and retried by `retry` on a later day. Usage: `data/autopilot/board_usage.json`.
- **Back-off.** A captcha, "unusual activity", security-check or rate-limit
  page records the job as `blocked` and leaves that board alone for
  `backoff_minutes`. Captchas are never solved.
- **Never twice.** The ledger (`history.jsonl`) is checked before every
  direct apply/retry; a job recorded as submitted is not applied to again.

### Screening questions and answer memory

Each question on a form is answered in this order, and each answer's source
is recorded (`profile`, `form_answers`, `remembered`, `ai`):

1. **profile** - name, email, phone, location, LinkedIn/portfolio/GitHub,
   current company/title, total years of experience.
2. **form_answers** - `form_answers:` in the config (below), including
   `custom_answers` for any question text you want to pre-answer.
3. **remembered** - `data/autopilot/answers.json`: answers you gave earlier,
   keyed by the normalised question text (case/punctuation ignored).
4. **ai** - only for low-risk *free-text* questions ("Why this role?"), only
   from your profile facts, only above `ai_min_confidence`. Never for
   yes/no, dropdown or legal questions (work authorization, sponsorship,
   criminal record, disability, veteran status, demographics, consents).
5. Otherwise the question is left empty. In submit mode a job with an empty
   *required* question is **not submitted**: it is recorded as
   `needs_answers` and the questions are saved in `data/autopilot/pending.json`.

```bash
python -m app.autopilot pending   # what is waiting on you, and why
python -m app.autopilot answer    # answer the questions; saved to answer memory
python -m app.autopilot retry     # re-apply jobs whose blocker is cleared
python -m app.autopilot activity  # recent step-by-step activity
```

### Statuses

Every applied job ends with one of these `submission_status` values in the
ledger (and in the activity log):

| Status | Meaning | Ledger outcome |
|---|---|---|
| `submitted` | a confirmation page/message was seen (never set without one) | submitted |
| `filled` | review mode: filled, you did not submit before `review_timeout_seconds` | skipped |
| `needs_answers` | required questions without a trustworthy answer; see `pending` | skipped |
| `needs_reconnect` | board session missing/expired (or Workday email unverified) | skipped |
| `blocked` | captcha / rate-limit / security page; board backing off | skipped |
| `deferred` | daily cap reached | skipped |
| `already_applied` | the board says you already applied | skipped |
| `unconfirmed` | Submit was clicked but no confirmation appeared: check by hand | failed |
| `failed` | anything else; screenshot in `data/autopilot/screenshots/` | failed |

`needs_answers`, `needs_reconnect`, `blocked` and `deferred` jobs are kept in
`data/autopilot/pending.json` with the full job, so `retry` can apply to them
without waiting for them to be discovered again.

### Live activity log

Every step (open, fill, answer + source, upload, next step, submit,
confirmation, result) is appended to `data/autopilot/activity.jsonl` as
`{job_id, step, message, timestamp, board, status, screenshot_path}` and
published on an in-process event bus the web API can stream (see
`docs/browser_automation.md`).

## How a job is chosen

1. **Filters** (`filters:`) drop jobs outright: work arrangement, keywords,
   technologies, countries/cities, salary floor, company black/whitelist,
   minimum skill overlap with your profile.
2. **Score** (0–100) weighs skills 40%, experience 15%, location 15%, remote
   preference 10%, salary 10%, company preference 10%.
3. **Decision**: APPLY if the score ≥ `thresholds.apply_score_threshold` and
   no more than `max_missing_required_skills` required skills are missing.
4. **Cap**: only the best `max_applications_per_run` APPLY jobs are handled
   per run; the rest stay unrecorded and compete again next run.

Run `preview` after changing any of these to see the effect before applying.

## Documents

For each job, a `ResumeBlueprint` is built from the posting and your profile
(which projects, experiences and skills to put first). Then the resume and
cover letter are generated, with the LLM rewriting the summary and bullets
when `enhance_with_llm: true` and an API key is set. Each folder contains
`resume.{md,html,pdf}`, `cover_letter.{md,html,pdf}`, `job.json` and `ats_report.json`
(ATS match score, missing keywords, naturalness; see `docs/ats.md`). Set
`resume_file:` to upload your own PDF instead of the generated resume.

## Form answers

Name, email, phone and location come from your profile. Everything else
comes from `form_answers:`. For dropdowns, the answer is matched to the
option labels (case-insensitive; "yes"/"no" and number ranges such as
"3-5 years" are understood).

```yaml
form_answers:
  work_authorization: "Authorized to work"   # text/dropdown version of the question
  authorized_to_work: true                   # Yes/No version
  visa_sponsorship_required: false
  notice_period: "30 days"
  salary_expectation: "Negotiable"
  current_ctc: "12 LPA"                      # India
  expected_ctc: "18 LPA"                     # falls back to salary_expectation
  # years_of_experience: "5"                 # default: computed from your profile
  # github_url: https://github.com/you
  accept_terms: true                         # tick "I agree to the privacy policy" boxes
  custom_answers:
    "Are you willing to relocate?": "Yes"
```

Any question without an answer is never guessed (see "Screening questions
and answer memory" above).

## API

With the API running (`uvicorn app.main:app`), the same controls are
available over HTTP. The config path comes from `AUTOPILOT_CONFIG`.

| Method | Path | |
|---|---|---|
| GET | `/api/v1/autopilot/status` | mode, companies, scheduler state, last run report |
| GET | `/api/v1/autopilot/preview` | matching jobs with scores |
| POST | `/api/v1/autopilot/run` | one run now (409 if one is already running) |
| POST | `/api/v1/autopilot/start` / `stop` | the repeating schedule |
| GET | `/api/v1/autopilot/history?limit=50` | processed jobs |

## Known limitations

- **Portal selectors are best-effort** (Sprint 10). Greenhouse, Lever and
  Ashby forms vary by company and change over time; expect some fields or
  the success check to miss on some boards. This is why `review` mode
  exists. Fix selectors in `app/browser_automation/portal.py`.
- **Job-board selectors are unverified.** The LinkedIn, Naukri, Indeed,
  Foundit, Workday and generic adapters were built without access to the live
  sites; expect to fix selectors. Each adapter keeps them in one `SELECTORS`
  dict at the top of `app/browser_automation/flows/<board>.py`.
- **CAPTCHAs are not bypassed.** A captcha / security page is recorded as
  `blocked` and the board is left alone for `backoff_minutes`.
- Forms inside iframes (other than the Greenhouse embed) and sites that need
  an account (except Workday) are not filled by the generic adapter.
- Failed and review-timeout jobs are recorded and not retried automatically.
  `needs_answers` / `needs_reconnect` / `blocked` / `deferred` jobs are
  retried by `python -m app.autopilot retry` once their blocker is cleared.

## Code map

| File | Responsibility |
|---|---|
| `config.py` | `AutopilotConfig` (YAML), `RunMode`, `CompanyBoard`, `BoardSearch` |
| `crossboard.py` | merge copies of one job found on several boards, preferring a direct company apply |
| `profile_file.py` | `CareerProfile` from YAML, no database |
| `blueprint.py` | `CareerProfile` → `CareerContext`, `DiscoveredJob` → `JobPostingInput`, per-job blueprint |
| `portals.py` | per-job portal detection, application URL resolution, provider stamping, tolerant navigation |
| `documents.py` | save MD/HTML/PDF per job; upload PDFs, optional cover letter |
| `dispatcher.py` | one job through generation and dry run / review / submit; routes board jobs to `AutoApplyEngine`; `apply_job`, `retry_pending` |
| `service.py` | discover → decide → cap → dispatch → record; scheduling |
| `__main__.py` | CLI |
| `app/api/autopilot.py` | HTTP endpoints |
