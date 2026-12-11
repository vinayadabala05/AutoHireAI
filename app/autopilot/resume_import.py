"""Turn an existing resume (PDF, DOCX, TXT or Markdown) into a draft profile.

The draft is returned as YAML for the person to review and save; nothing is
saved here. With an LLM configured the whole resume is structured
(experience, projects, education, skills). Without one, the contact details,
links and skills are extracted by rule and the rest of the current profile is
kept, with the resume text attached as a comment to copy from.

Only what the resume says goes into the draft: the prompt forbids inventing,
and every skill must appear in the resume text.
"""

import io
import json
import re
import zipfile
from typing import Any
from xml.etree import ElementTree

import yaml
from loguru import logger

from app.ats.keywords import find_keywords
from app.autopilot.profile_file import profile_from_dict
from app.llm.models import LLMRequest
from app.llm.service import LLMService

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?:\+?\d{1,3}[\s-]?)?(?:\(?\d{2,5}\)?[\s-]?)?\d{3,5}[\s-]?\d{4,5}")
_LINKEDIN = re.compile(r"(?:https?://)?(?:[a-z]{2,3}\.)?linkedin\.com/in/[\w%-]+/?", re.I)
_GITHUB = re.compile(r"(?:https?://)?github\.com/[\w-]+/?", re.I)
_URL = re.compile(r"https?://[^\s|,;)]+", re.I)
_MAX_CHARS = 30000

_SYSTEM = (
    "You convert resumes into structured data. Use only facts written in the resume. "
    "Never invent employers, titles, dates, numbers, degrees or skills. If something is "
    "missing, leave the field out. Keep the candidate's own wording for achievements."
)
_PROMPT = """Convert this resume into JSON with exactly these keys:

personal_info: {{full_name, email, phone, location, headline, summary, linkedin_url, portfolio_url}}
experience: list of {{title, company_name, location, start_date (YYYY-MM-DD, use day 01 if only month/year), end_date (YYYY-MM-DD or null), is_current (bool), description, achievements (list of strings, one per bullet), technologies (list)}}
projects: list of {{name, description, technologies (list), achievements (list), github_url}}
education: list of {{institution, degree, field_of_study, start_date, end_date}}
skills: list of {{name, category}} where category is one of language, framework, database, cloud, devops_tool, tool, soft_skill, other
certificates: list of {{name, issuer, issue_date}}

Return only the JSON object.

RESUME:
{text}
"""  # noqa: E501 - prompt text


class ResumeImportError(ValueError):
    pass


# --------------------------------------------------------------------------- text


def extract_text(data: bytes, filename: str) -> str:
    name = filename.lower()
    if name.endswith(".pdf"):
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise ResumeImportError("PDF support needs the 'pypdf' package.") from exc
        try:
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
        except Exception as exc:  # noqa: BLE001 - any parser failure is a bad file
            raise ResumeImportError(f"Could not read this PDF: {exc}") from exc
    elif name.endswith(".docx"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                xml = zf.read("word/document.xml")
        except (zipfile.BadZipFile, KeyError) as exc:
            raise ResumeImportError("Could not read this DOCX file.") from exc
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        root = ElementTree.fromstring(xml)
        lines = []
        for para in root.iter(f"{ns}p"):
            lines.append("".join(t.text or "" for t in para.iter(f"{ns}t")))
        text = "\n".join(lines)
    elif name.endswith((".txt", ".md")):
        text = data.decode("utf-8", errors="replace")
    else:
        raise ResumeImportError("Upload a PDF, DOCX, TXT or MD file.")
    text = re.sub(r"[ \t]+", " ", text).strip()
    if len(text) < 80:
        raise ResumeImportError(
            "Almost no text was found. If the resume is a scanned image, export it "
            "again as a text PDF, or paste the text into a .txt file."
        )
    return text[:_MAX_CHARS]


# --------------------------------------------------------------------------- rules


def rule_based_fields(text: str) -> dict[str, Any]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    personal: dict[str, Any] = {}
    if lines and len(lines[0].split()) <= 5 and not _EMAIL.search(lines[0]):
        personal["full_name"] = lines[0].title() if lines[0].isupper() else lines[0]
    if m := _EMAIL.search(text):
        personal["email"] = m.group(0)
    for m in _PHONE.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 10 <= len(digits) <= 13:
            personal["phone"] = m.group(0).strip()
            break
    if m := _LINKEDIN.search(text):
        url = m.group(0)
        personal["linkedin_url"] = url if url.startswith("http") else f"https://{url}"
    if m := _GITHUB.search(text):
        url = m.group(0)
        personal["portfolio_url"] = url if url.startswith("http") else f"https://{url}"
    elif (m := _URL.search(text)) and "linkedin.com" not in m.group(0):
        personal["portfolio_url"] = m.group(0)
    counts = find_keywords(text, include_soft=False)
    skills = [{"name": name} for name, _ in sorted(counts.items(), key=lambda kv: -kv[1])]
    return {"personal_info": personal, "skills": skills}


# --------------------------------------------------------------------------- llm


def _json_from(content: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", content, re.S)
    if not match:
        raise ValueError("no JSON object in the reply")
    data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return data


def _only_resume_skills(data: dict[str, Any], text: str) -> list[str]:
    """Drop any skill the model listed that is not written in the resume."""
    lowered = text.lower()
    dropped = []
    kept = []
    for skill in data.get("skills") or []:
        name = str(skill.get("name") if isinstance(skill, dict) else skill or "").strip()
        if name and name.lower() in lowered:
            kept.append(skill if isinstance(skill, dict) else {"name": name})
        elif name:
            dropped.append(name)
    data["skills"] = kept
    return dropped


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [_clean(v) for v in value if v not in (None, "", [], {})]
    return value


# --------------------------------------------------------------------------- main


async def draft_profile(
    data: bytes,
    filename: str,
    current: dict[str, Any] | None = None,
    llm: LLMService | None = None,
) -> dict[str, Any]:
    """Return {"yaml", "used_llm", "warnings"} for the person to review."""
    text = extract_text(data, filename)
    current = dict(current or {})
    warnings: list[str] = []
    draft: dict[str, Any] | None = None
    used_llm = False

    service = llm
    if service is None:
        try:
            service = LLMService()
        except Exception:  # noqa: BLE001 - no provider configured
            service = None
    configured = bool(service and service.provider.config.is_configured)
    if configured and service is not None:
        try:
            reply = await service.generate(
                LLMRequest(
                    prompt=_PROMPT.format(text=text),
                    system_prompt=_SYSTEM,
                    temperature=0.0,
                    max_tokens=6000,
                )
            )
            parsed = _json_from(reply.content)
            dropped = _only_resume_skills(parsed, text)
            if dropped:
                warnings.append(
                    "Skills not found in the resume text were left out: " + ", ".join(dropped)
                )
            parsed = _clean(parsed)
            profile_from_dict(parsed)  # must be a valid profile
            draft, used_llm = parsed, True
        except Exception as exc:  # noqa: BLE001 - fall back to rules
            logger.warning("LLM resume import failed, using rules: {}", exc)
            warnings.append(f"AI structuring failed ({exc}); used basic extraction instead.")

    if draft is None:
        found = rule_based_fields(text)
        draft = dict(current)
        personal = dict(current.get("personal_info") or {})
        personal.update(found["personal_info"])
        draft["personal_info"] = personal
        if found["skills"]:
            draft["skills"] = found["skills"]
        if not configured:
            warnings.append(
                "No AI key is set, so only contact details, links and skills were filled in. "
                "Copy your experience, projects and education from the resume text at the "
                "bottom into the matching sections, or set ANTHROPIC_API_KEY and import again."
            )

    body = yaml.safe_dump(draft, sort_keys=False, allow_unicode=True, default_flow_style=False)
    if not used_llm:
        quoted = "\n".join(f"#   {ln}" for ln in text.splitlines() if ln.strip())
        body += "\n# ---- Resume text (for copying; comments are ignored) ----\n" + quoted + "\n"
    return {"yaml": body, "used_llm": used_llm, "warnings": warnings}
