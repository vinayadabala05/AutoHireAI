# Dashboard

The dashboard is the web app for the whole flow: find jobs everywhere, tailor
a resume per job, then autofill and apply. It is plain HTML and JavaScript in
`web/`, served by the API, so there is no build step.

```bash
poetry run uvicorn app.main:app      # then open http://127.0.0.1:8000
```

The browser that logs in to job boards and fills forms opens on the machine
running the API, so run it on your own computer.

## Screens

| Screen | What you do there |
|---|---|
| **Jobs** | Press **Find new jobs** to search every board and company you set up. Jobs are ranked by match score (ATS score once a resume exists). Filter by board or status, then **Apply** to one job, **Apply to selected**, or **Apply to all top matches** (the best APPLY-decision jobs, up to *Applications per run*). |
| **Job detail** | The tailored resume, its ATS score and breakdown, keywords you match, keywords you have but the resume lacks, and keywords that are not in your profile (never added for you). **Tailor resume** writes or rewrites the documents without applying. |
| **Activity** | Every step of every application, live. A job shows as submitted only after the confirmation page is seen. |
| **Questions** | Form questions the agent could not answer from your profile. Answer once: the answer is remembered for every future form, and the waiting jobs are retried. |
| **Connections** | Log in once to LinkedIn, Naukri, Indeed, Foundit and Glassdoor in the browser window that opens. Your password is never stored. For each board, choose whether you click Submit yourself (default) or it submits for you, and set a daily cap. |
| **Profile** | **Import from my resume** (PDF, DOCX, TXT) drafts the whole profile for you to check and save; with an AI key it reads experience, projects and education too, without one it fills contact details, links and skills. Then contact details, summary and skills, an optional resume PDF of your own, and the full profile as YAML (experience, projects, education). This is the only source of facts for resumes and answers. |
| **Search setup** | Target roles, run mode, applications per run, ATS target, job board searches, company career sites, and the automatic search schedule. **Check sources** runs one small search on every saved source and says which work, which are blocked, which need an API key, and which found nothing, with sample jobs and a report you can copy. |

## How it fits together

- **Jobs** come from `app/job_discovery` providers (see [job_discovery.md](job_discovery.md)). They are stored in `data/autopilot/catalog.json` with board, apply link, description, score and reasons, so applying later needs no new search. Scheduled runs add to the same catalog.
- **Resumes** are tailored by `app/ats` (see [ats.md](ats.md)): the score target defaults to 90, and only facts from your profile are used. A job that needs a skill you don't have stays below target and says why.
- **Applying** goes through `AutopilotDispatcher.apply_job`, one job at a time in the background, recorded in the same ledger as CLI runs, so a job is never applied to twice. Board sessions, answer memory, pending questions and the activity log are in `app/browser_automation` (see [browser_automation.md](browser_automation.md)).
- **Status** comes from, in order: what the dispatcher set for the job (queued, applying, needs_answers, needs_reconnect, blocked, ...), the ledger (submitted, failed, ...), whether documents exist (resume ready), otherwise new.
- **Saving settings or the profile** validates against the real models first and keeps the previous file as `.bak`. If an application is in progress, the new settings take effect once it finishes.

## API

All under `/api/v1`. The existing `/api/v1/autopilot/*` endpoints (status, preview, run, start, stop, history) still work.

| Method | Path | |
|---|---|---|
| GET | `/jobs` | catalog with status and ATS score |
| POST | `/jobs/refresh` | search every source now |
| GET | `/jobs/{id}` | detail, description, ATS report, resume links |
| POST | `/jobs/{id}/tailor` | write or rewrite the resume and ATS report |
| GET | `/jobs/{id}/resume.html`, `/jobs/{id}/resume.pdf` | the tailored resume |
| POST | `/jobs/apply` `{job_ids, force}` | queue applications |
| POST | `/jobs/apply-all` | queue the top matches |
| GET | `/activity?limit=` | recent activity |
| GET | `/activity/stream` | live activity (Server-Sent Events) |
| GET | `/questions` | unanswered questions, one row per distinct question |
| POST | `/questions/answers` `{answers:[{id, answer}], retry}` | remember answers, retry ready jobs |
| GET | `/boards` | sessions, mode, daily cap, usage, back-off |
| POST | `/boards/{board}/connect`, `/boards/{board}/disconnect` | log in or out |
| PUT | `/boards/{board}` `{mode, daily_cap}` | per-board settings |
| POST | `/sources/check` | one-page test of every saved source |
| POST | `/profile/import` | draft a profile from a resume (raw body, `X-Filename`); not saved |
| GET, PUT | `/settings` | the editable part of `config/autohire.yaml` |
| GET, PATCH, PUT | `/profile` | the profile (fields, or full YAML) |
| POST, DELETE | `/profile/resume` | upload your own resume (raw body, `X-Filename` header) |

Only this computer can use the dashboard: other devices, other websites and DNS-rebinding tricks are refused, and saved board logins are encrypted. See [security.md](security.md), which also covers optional token access for Docker or another device.
