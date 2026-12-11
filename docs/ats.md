# ATS Scoring and Honest Resume Tailoring

`app/ats/` scores every resume the autopilot generates against the job it is
for, tailors it toward a target ATS match score (default 90) using **only the
candidate's real facts**, and runs natural-writing checks so the result reads
as written by a person. A report is saved as `ats_report.json` in each job's
application folder.

```
generate (ResumeGenerationService + blueprint)
   └─► score (AtsScorer)  +  naturalness (Humanizer)
         └─► deterministic pass ─► [LLM revise ─► re-score] × max_rounds ─► best honest version
```

## Package

| File | Responsibility |
|---|---|
| `models.py` | `AtsSettings` (config), `AtsReport`, `AtsBreakdown`, `KeywordMatch`, `HumanReport`, `HumanFlag`, `TailorResult` |
| `keywords.py` | Keyword detection with synonym/abbreviation normalisation. Extends the shared `app.intelligence.keyword_extractor` vocabulary (JS/JavaScript, k8s/Kubernetes, Postgres/PostgreSQL, Golang/Go, REST/RESTful, Node/Node.js, ...). Ambiguous spellings (`Go`, `R`, `Express`, `Spring`, `Swift`...) match with exact case only. |
| `facts.py` | `ProfileFacts`: what the candidate can claim, and `violations(text)`, the guard that rejects any rewrite introducing an unknown skill, number, date, degree or name. |
| `scorer.py` | `AtsScorer.score(resume, job, profile=..., html=...) -> AtsReport` |
| `humanizer.py` | `Humanizer.check()` / `cleanup()` / `rewrite()` (prompt `prompts/resume/natural_rewrite.txt`) |
| `tailor.py` | `ResumeTailor.tailor(job, profile, document=...) -> TailorResult` |

## Score breakdown

Each category is scored 0-100, then weighted (weights are also in every report):

| Field | Weight | How it is measured |
|---|---|---|
| `hard_skills` | 45 | Tools/languages/platforms from the posting. Required keywords weigh 3, nice-to-haves 1.5 (text under "Nice to have", "Preferred", "Bonus", "... is a plus"); each extra mention in the posting adds 25% (max +100%). A keyword the posting repeats needs 2 mentions on the resume for full credit (1 mention = 80%). `DiscoveredJob.skills` count as required. |
| `job_title` | 10 | Exact posting title on the resume = 100; title without seniority/team words ("Senior Backend Engineer, Payments" -> "backend engineer") = 85; otherwise share of title words found x 60. |
| `soft_skills` | 5 | Share of soft skills from the posting (communication, collaboration...) on the resume. |
| `education` | 5 | Lowest degree level the posting names vs. highest on resume/profile. 50 if a lower degree; at least 60 when the posting says "or equivalent experience". |
| `experience_years` | 5 | Largest "N+ years" in the posting vs. merged non-intern experience (from the profile, or parsed from date ranges in the Experience section). |
| `sections` | 10 | Standard headings present: Summary, Experience, Skills, Education (25 each). |
| `parseability` | 15 | 100 minus penalties: no email in body (-25), no phone (-5), Markdown tables (-20), images (-15), odd bullet glyphs (-5), emoji (-5), mixed date formats (-10); and on the HTML that is printed to PDF: layout tables (-20), images/SVG (-15), CSS columns/grid/flex/float (-20), header/footer or fixed content (-15), absolutely positioned text boxes (-15), non-standard fonts (-5). |
| `length` | 5 | 350-1000 words = 100, tapering outside. |

The report also lists `matched_keywords`, `missing_keywords` (all), split into
`missing_on_resume` ("you have it but it isn't on the resume") and
`missing_from_profile` ("not in your profile") when a profile is supplied,
`missing_soft_skills`, `parse_issues`, years/education found, and `fixes`
(concrete, actionable strings).

## Natural-writing checks

`Humanizer.check(markdown)` looks only at prose (summary, bullets, role and
project descriptions; not headings, dates, skills lists or education) for:

- overused stock phrases and words: "spearheaded", "leveraged", "utilized",
  "delve", "seamless(ly)", "robust", "cutting-edge", "dynamic",
  "results-driven", "passionate", "synergy", "in today's fast-paced ...",
  "testament to", "innovative", "world-class" and others (`AI_PHRASES`)
- em-dash overuse (more than 2 in prose, or 2 in one line)
- repeated sentence openings (more than max(2, 40%) of bullets start with the same word)
- uniform bullet length (5+ bullets with word-count variation under 15%)
- formulaic structure (70%+ of bullets follow "did X, resulting in Y%")
- adjective piles (3+ stock adjectives in one line)

Naturalness is 100 minus capped penalties. `cleanup()` makes
meaning-preserving edits only (plain verbs, dropping filler, commas for
em-dashes). `rewrite()` asks the LLM for plain, specific, varied wording
grounded in the given facts. These are writing-quality checks. They are not
designed or marketed to evade AI detectors, and no tricks such as invisible
characters or look-alike letters are used.

## Tailoring and the no-fabrication rule

`ResumeTailor` works with or without an LLM:

1. **Deterministic pass (always):** Skills rebuilt from the profile, grouped
   by category with job-relevant skills and groups first; technologies the
   candidate used in a role or project that the job asks for are surfaced
   into Skills. Bullets matching the job move up in each role (roles stay in
   date order); the most relevant projects move first. The headline is set
   to the candidate's own closest title (headline or a past role title) when
   that matches the posting better. The summary gets one sentence ("Hands-on
   experience with X, Y and Z.") naming top job keywords the candidate has
   that the summary lacks. Stock phrases are cleaned up.
2. **LLM rounds (only when an LLM key is configured), up to `max_rounds`:**
   the summary and up to `max_bullet_rewrites_per_round` bullets (flagged
   lines, and one bullet per role/project that can honestly carry a missing
   keyword from that same role) are rewritten, then re-scored. Stops at the
   target or when a round makes no progress.

**Hard rule:** nothing is added that isn't in the profile. Each rewrite is
checked by `ProfileFacts.violations()`, scoped to the role or project the
bullet belongs to; any new skill/tool, number (metrics, dates), degree, or
capitalised name (employer, product, title) gets the rewrite thrown away. The
final document is then compared with the starting one, and the tailor
reverts if anything new got through. If the target can't be reached honestly,
the best version is kept, `target_met` is false, and `reason` lists the
missing skills and weak categories.

The best version is chosen by (naturalness >= `min_naturalness`, ATS score,
naturalness).

## Configuration (`config/autohire.yaml`)

```yaml
ats:
  enabled: true                 # false = skip scoring/tailoring entirely
  target_score: 90              # ATS match score to aim for (0-100)
  max_rounds: 3                 # LLM revise-and-rescore rounds (needs an API key)
  humanize: true                # natural-writing checks + cleanup
  min_naturalness: 70           # naturalness needed for target_met
  max_bullet_rewrites_per_round: 8
```

## `ats_report.json`

```json
{
  "score": 93.5, "target_score": 90, "target_met": true, "reason": "",
  "breakdown": {"hard_skills": 100, "job_title": 85, "soft_skills": 100, "education": 100,
                "experience_years": 100, "sections": 100, "parseability": 100, "length": 50,
                "weights": {"hard_skills": 45, "...": 0}},
  "matched_keywords": ["Python", "FastAPI"],
  "missing_keywords": {"on_profile_not_on_resume": [], "not_in_profile": ["Kafka"],
                       "soft_skills": [], "all": ["Kafka"]},
  "fixes": ["..."], "parse_issues": [],
  "naturalness": {"score": 96, "flags": [{"line_number": 7, "line": "...", "kind": "ai_phrase", "detail": "..."}]},
  "rounds": 1, "score_history": [78.2, 88.0, 93.5], "used_llm": true,
  "rejected_rewrites": ["bullet rewrite rejected: skill/tool 'Kubernetes' is not in the profile"],
  "generated_at": "2026-12-11T10:00:00+00:00"
}
```

## API for callers

```python
from app.ats import AtsScorer, AtsSettings, Humanizer, ResumeTailor
from app.autopilot.documents import score_resume_for_job, rescore_application_folder

report = AtsScorer().score(resume_md_or_document, job, profile=profile, html=None)
result = await ResumeTailor(resume_service, llm_service, AtsSettings()).tailor(
    job, profile, document=None, use_llm=None)   # generates the resume when document=None
result.summary()                                  # the ats_report.json payload
score_resume_for_job(Path(".../resume.md"), job, profile)        # -> AtsReport
rescore_application_folder(Path(".../acme_1234"), profile)       # refreshes ats_report.json
```

`job` may be a `DiscoveredJob`, a `JobPostingInput`, or (for the scorer) raw
posting text.

## Autopilot integration

`DocumentRenderer.render()` calls `tailor_package()` before saving, so the
saved `resume.md/html/pdf` is the tailored version and
`RenderedDocuments.ats` / `.ats_report` / `.package` carry the result. ATS
failures are logged and never block an application. `job.json` now also
stores the posting description, requirements and skills, so a folder can be
re-scored later.

`DocumentRenderer` accepts `ats_settings`, `profile`, `llm_service` and
`use_llm` keyword arguments. Without `profile`, the generated resume itself
is the fact base (it was generated from the profile, so this is equivalent in
practice). Without `ats_settings`, defaults apply.

## Limitations

- Keyword coverage is limited to the curated vocabulary (~200 terms plus
  spellings). Unusual domain terms in a posting are only counted when they
  appear in `DiscoveredJob.skills`.
- Required vs nice-to-have is detected from headings and inline markers
  ("preferred", "a plus", "bonus"); postings without such cues treat
  everything as required.
- The fact guard is deliberately strict: an LLM rewrite that uses an ordinary
  capitalised word not in the profile is discarded (costs a rewrite, never
  adds an untrue claim).
- Text-only scoring: real ATS parsers differ by vendor; parseability checks
  inspect the HTML that is printed to PDF, not the PDF bytes.
- Without an LLM key only deterministic tailoring runs; some resumes then
  stay below the target even when the candidate has the skills.
