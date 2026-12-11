"""Saving generated documents and uploading them to application forms.

`DocumentUploader` (Sprint 10) uploads the resume and cover letter as `.md`
files, which most applicant tracking systems reject (they expect PDF/DOCX).
`DocumentRenderer` writes every package to
`data/autopilot/applications/<company>_<job_id>/` as Markdown, HTML, and
(when Chromium is installed) PDF, so you can always see exactly what was
sent. `AutopilotUploader` then uploads those PDFs, or your own
`resume_file`, and treats the cover-letter field as optional, since many
forms don't have one.

Before saving, each resume goes through `app.ats.ResumeTailor` (unless
`ats.enabled` is false): it is scored against the job, tailored with the
candidate's real facts, and the result is written to `ats_report.json`
next to the documents. `score_resume_for_job()` and
`rescore_application_folder()` re-score a resume on demand (for the API).
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger
from playwright.async_api import Locator, Page, async_playwright

from app.application_planning.models import ApplicationPackage
from app.ats.humanizer import Humanizer
from app.ats.models import AtsReport, AtsSettings, TailorResult
from app.ats.scorer import AtsScorer
from app.ats.tailor import ResumeTailor
from app.browser_automation.exceptions import UploadError
from app.browser_automation.models import FormFieldType, UploadResult
from app.browser_automation.uploader import DocumentUploader
from app.career_profile.models import CareerProfile
from app.cover_letter.service import CoverLetterGenerationService
from app.intelligence.models import JobPostingInput
from app.job_discovery.models import DiscoveredJob
from app.llm.service import LLMService
from app.resume.models import ResumeDocument
from app.resume.service import ResumeGenerationService

_UPLOAD_CHECKS = 10
_UPLOAD_CHECK_INTERVAL_MS = 500
_PLACEHOLDER = re.compile(r"_No [^_]+ on file\._")


@dataclass
class RenderedDocuments:
    folder: Path
    resume_markdown: Path
    cover_letter_markdown: Path
    resume_html: Path
    cover_letter_html: Path
    resume_pdf: Path | None = None
    cover_letter_pdf: Path | None = None
    ats_report: Path | None = None
    ats: dict[str, Any] | None = None
    """The `ats_report.json` payload: score, breakdown, missing keywords,
    naturalness, target_met. None when ATS tailoring is disabled or failed."""
    package: ApplicationPackage | None = None
    """The package as saved (with the tailored resume)."""


class DocumentRenderer:
    def __init__(
        self,
        resume_service: ResumeGenerationService,
        cover_letter_service: CoverLetterGenerationService,
        output_dir: Path,
        render_pdf: bool = True,
        *,
        ats_settings: AtsSettings | None = None,
        profile: CareerProfile | None = None,
        llm_service: LLMService | None = None,
        use_llm: bool | None = None,
        tailor: ResumeTailor | None = None,
    ) -> None:
        """`profile` makes the candidate's profile the source of truth for
        tailoring (without it, the generated resume itself is). `use_llm`
        defaults to "an LLM API key is configured"; pass the autopilot's
        `enhance_with_llm` decision to keep the two in step."""
        self._resume_service = resume_service
        self._cover_letter_service = cover_letter_service
        self._output_dir = output_dir
        self._render_pdf = render_pdf
        self._ats_settings = ats_settings or AtsSettings()
        self._profile = profile
        self._use_llm = use_llm
        self._tailor = tailor or ResumeTailor(
            resume_service,
            llm_service or resume_service.llm_service,
            self._ats_settings,
            html_renderer=self.resume_print_html,
        )

    def resume_print_html(self, document: ResumeDocument) -> str:
        """The resume HTML exactly as it is printed to PDF (with the print CSS)."""
        html = self._resume_service.to_html(document)
        return html.replace("</head>", f"<style>{_PRINT_CSS}</style>\n</head>", 1)

    async def tailor_package(
        self, package: ApplicationPackage, job: DiscoveredJob
    ) -> tuple[ApplicationPackage, TailorResult | None]:
        """Score and tailor the package's resume for `job`. Never raises: on
        any failure the package is returned unchanged with no result."""
        if not self._ats_settings.enabled:
            return package, None
        try:
            result = await self._tailor.tailor(
                job, self._profile, document=package.resume_document, use_llm=self._use_llm
            )
        except Exception as exc:
            logger.bind(company=package.company).warning(
                "ATS tailoring failed ({}); using the resume as generated.", exc
            )
            return package, None
        logger.bind(company=package.company).info(
            "ATS score {} (target {}, met: {}); naturalness {}.",
            result.ats.score,
            result.target_score,
            result.target_met,
            result.human.score if result.human else "n/a",
        )
        tailored = package.model_copy(
            update={"resume_document": result.document, "resume_markdown": result.markdown}
        )
        return tailored, result

    def polish(self, package: ApplicationPackage) -> ApplicationPackage:
        """Drop resume sections that only say "_No <x> on file._".

        The resume generator emits that placeholder for empty profile
        sections (e.g. no certificates). It's useful in a preview but must
        never reach an employer.
        """
        document = package.resume_document
        kept = [s for s in document.sections if not _PLACEHOLDER.fullmatch(s.content.strip())]
        if len(kept) == len(document.sections):
            return package
        cleaned = document.model_copy(update={"sections": kept})
        return package.model_copy(
            update={
                "resume_document": cleaned,
                "resume_markdown": self._resume_service.to_markdown(cleaned),
            }
        )

    async def render(self, package: ApplicationPackage, job: DiscoveredJob) -> RenderedDocuments:
        folder = self._output_dir / f"{_slug(package.company)}_{package.job_id[:12]}"
        folder.mkdir(parents=True, exist_ok=True)
        package, ats_result = await self.tailor_package(package, job)

        resume_html = self._resume_service.to_html(package.resume_document)
        cover_letter_html = self._cover_letter_service.to_html(package.cover_letter_document)
        docs = RenderedDocuments(
            folder=folder,
            resume_markdown=_write(folder / "resume.md", package.resume_markdown),
            cover_letter_markdown=_write(folder / "cover_letter.md", package.cover_letter_markdown),
            resume_html=_write(folder / "resume.html", resume_html),
            cover_letter_html=_write(folder / "cover_letter.html", cover_letter_html),
            package=package,
        )
        if ats_result is not None:
            docs.ats = ats_result.summary()
            docs.ats_report = _write(folder / "ats_report.json", json.dumps(docs.ats, indent=2))
        _write(
            folder / "job.json",
            json.dumps(
                {
                    "title": job.title,
                    "company": job.company,
                    "location": job.location,
                    "posting_url": job.source_url,
                    "application_url": package.application_url,
                    "generated_at": package.generated_at.isoformat(),
                    "description": job.description,
                    "requirements": job.requirements,
                    "skills": job.skills,
                },
                indent=2,
            ),
        )

        if self._render_pdf:
            try:
                name = _file_stem(package.resume_document.full_name)
                docs.resume_pdf = folder / f"{name}_Resume.pdf"
                docs.cover_letter_pdf = folder / f"{name}_Cover_Letter.pdf"
                await html_to_pdf(
                    [(resume_html, docs.resume_pdf), (cover_letter_html, docs.cover_letter_pdf)]
                )
            except Exception as exc:
                docs.resume_pdf = docs.cover_letter_pdf = None
                logger.warning(
                    "PDF rendering failed ({}); only Markdown/HTML were saved. "
                    "Run `playwright install chromium` to enable PDFs.",
                    exc,
                )
        logger.bind(company=package.company).info("Saved application documents to {}", folder)
        return docs


def score_resume_for_job(
    resume: ResumeDocument | str | Path,
    job: DiscoveredJob | JobPostingInput | str,
    profile: CareerProfile | None = None,
    *,
    html: str | None = None,
) -> AtsReport:
    """Score one resume against one job. `resume` may be a `ResumeDocument`,
    Markdown/plain text, or a path to a `.md`/`.txt` file."""
    if isinstance(resume, Path):
        resume = resume.read_text(encoding="utf-8")
    return AtsScorer().score(resume, job, profile=profile, html=html)


def rescore_application_folder(
    folder: Path,
    profile: CareerProfile | None = None,
    settings: AtsSettings | None = None,
    *,
    write: bool = True,
) -> dict[str, Any]:
    """Re-score the `resume.md` in an application folder against its `job.json`
    (e.g. after you edited the resume by hand) and refresh `ats_report.json`.

    Returns the same payload shape as the report written during a run.
    """
    settings = settings or AtsSettings()
    folder = Path(folder)
    markdown = (folder / "resume.md").read_text(encoding="utf-8")
    meta = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    job = JobPostingInput(
        title=meta.get("title", ""),
        description=meta.get("description", ""),
        requirements=list(meta.get("requirements") or []) + list(meta.get("skills") or []),
    )
    html_path = folder / "resume.html"
    html = html_path.read_text(encoding="utf-8") if html_path.exists() else None
    report = score_resume_for_job(markdown, job, profile, html=html)
    human = Humanizer().check(markdown) if settings.humanize else None
    met = report.score >= settings.target_score and (
        human is None or human.score >= settings.min_naturalness
    )
    previous: dict[str, Any] = {}
    report_path = folder / "ats_report.json"
    if report_path.exists():
        previous = json.loads(report_path.read_text(encoding="utf-8"))
    payload: dict[str, Any] = {
        **previous,
        "score": report.score,
        "target_score": settings.target_score,
        "target_met": met,
        "reason": "" if met else "; ".join(report.fixes[:5]),
        "breakdown": report.breakdown.model_dump(),
        "matched_keywords": report.matched_keywords,
        "missing_keywords": {
            "on_profile_not_on_resume": report.missing_on_resume,
            "not_in_profile": report.missing_from_profile,
            "soft_skills": report.missing_soft_skills,
            "all": report.missing_keywords,
        },
        "fixes": report.fixes,
        "parse_issues": report.parse_issues,
        "naturalness": (
            {"score": human.score, "flags": [f.model_dump() for f in human.flags]}
            if human
            else None
        ),
        "rescored": True,
    }
    if write:
        _write(report_path, json.dumps(payload, indent=2))
    return payload


async def html_to_pdf(items: list[tuple[str, Path]]) -> None:
    """Print each HTML document to PDF with headless Chromium."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            for html, path in items:
                await page.set_content(html, wait_until="load")
                await page.add_style_tag(content=_PRINT_CSS)
                await page.pdf(
                    path=str(path),
                    format="A4",
                    print_background=True,
                    margin={"top": "12mm", "bottom": "12mm", "left": "12mm", "right": "12mm"},
                )
        finally:
            await browser.close()


class AutopilotUploader(DocumentUploader):
    """Uploads the rendered PDFs (or your own resume file) for the current job.

    The autopilot runs browser steps one job at a time, so the dispatcher
    sets `current` just before each submission.
    """

    def __init__(self, resume_file: Path | None = None) -> None:
        super().__init__()
        self._resume_file = resume_file
        self.current: RenderedDocuments | None = None

    async def upload_resume(
        self, page: Page, package: ApplicationPackage, selector: str
    ) -> UploadResult:
        path = self._resume_file or (self.current.resume_pdf if self.current else None)
        if path is None:
            return await super().upload_resume(page, package, selector)
        return await self._upload(page, selector, Path(path), FormFieldType.RESUME_UPLOAD)

    async def _upload(
        self, page: Page, selector: str, path: Path, field_type: FormFieldType
    ) -> UploadResult:
        """Attach the file, then confirm the form registered it.

        React forms (e.g. Greenhouse) replace the file input with a chip
        showing the file name once a file is attached, so the base class's
        `input.files` check can't be relied on; the file name appearing on
        the page counts as confirmation too.
        """
        locator = page.locator(selector)
        if await locator.count() == 0:
            raise UploadError(f"No upload field found at selector '{selector}'.")
        await locator.set_input_files(str(path))
        for _ in range(_UPLOAD_CHECKS):
            if await _upload_registered(page, locator, path):
                logger.bind(field=field_type.value, path=str(path)).info("Uploaded document.")
                return UploadResult(field_type=field_type, file_path=str(path), uploaded=True)
            await page.wait_for_timeout(_UPLOAD_CHECK_INTERVAL_MS)
        raise UploadError(f"Upload to '{selector}' could not be verified.")

    async def upload_cover_letter(
        self, page: Page, package: ApplicationPackage, selector: str
    ) -> UploadResult:
        path = self.current.cover_letter_pdf if self.current else None
        try:
            if path is None:
                return await super().upload_cover_letter(page, package, selector)
            return await self._upload(page, selector, path, FormFieldType.COVER_LETTER_UPLOAD)
        except UploadError as exc:
            logger.info("Skipping cover letter upload: {}", exc)
            return UploadResult(
                field_type=FormFieldType.COVER_LETTER_UPLOAD,
                file_path=str(path or ""),
                uploaded=False,
            )


async def _upload_registered(page: Page, locator: Locator, path: Path) -> bool:
    try:
        if await locator.count() > 0 and await locator.first.evaluate(
            "el => !!(el.files && el.files.length > 0)", timeout=_UPLOAD_CHECK_INTERVAL_MS
        ):
            return True
    except Exception:
        pass  # input was swapped out of the DOM; fall back to the visible file name
    return await page.get_by_text(path.name, exact=False).count() > 0


def _write(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_") or "company"


_PRINT_CSS = """
@page { size: A4; }
html { font-size: 10.5pt; }
body {
  font-family: "Segoe UI", "Helvetica Neue", Arial, sans-serif;
  color: #1f2328; line-height: 1.4; margin: 0; max-width: none;
}
h1 { font-size: 20pt; margin: 0 0 2pt; letter-spacing: 0.2pt; }
h1 + p { margin: 0; font-size: 11.5pt; color: #444; }
h2 {
  font-size: 11pt; text-transform: uppercase; letter-spacing: 0.8pt; color: #1a4f8b;
  border-bottom: 1px solid #c9d3df; padding-bottom: 2pt; margin: 12pt 0 5pt;
}
h3 { font-size: 10.5pt; margin: 7pt 0 1pt; }
p { margin: 2pt 0 4pt; }
ul { margin: 2pt 0 4pt; padding-left: 14pt; }
li { margin: 1pt 0; }
a { color: inherit; text-decoration: none; }
h2, h3 { break-after: avoid; }
li, p { break-inside: avoid; }
"""


def _file_stem(full_name: str) -> str:
    """ "Jane Q. Doe" -> "Jane_Q_Doe": what a recruiter sees as the attachment name."""
    return re.sub(r"[^A-Za-z0-9]+", "_", full_name).strip("_") or "Candidate"
