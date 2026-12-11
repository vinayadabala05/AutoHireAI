"""Label matching: what is this form field asking for?

Used by the generic company-site adapter and the screening-question
answerer. A field is described by every human/DOM hint available (visible
label, `name`, `id`, `placeholder`, `aria-label`) and matched against
`FIELD_PATTERNS`, in order (so "first name" wins over "name", "expected
CTC" over "CTC"). The visible label is tried first, then the other hints.

`profile_values()` turns a `CareerProfile` + `FormFillOptions` into the
value for each matched field; `PROFILE_FIELDS` vs `FORM_ANSWER_FIELDS` says
which source an answer is attributed to.
"""

import re
from dataclasses import dataclass
from datetime import date

from app.browser_automation.models import FormFieldType, FormFillOptions
from app.career_profile.models import CareerProfile

# Ordered: the first matching pattern wins. Edit here to teach the matcher new wording.
FIELD_PATTERNS: list[tuple[FormFieldType, re.Pattern[str]]] = [
    (FormFieldType.COVER_LETTER_UPLOAD, re.compile(r"cover[\s_-]*letter", re.I)),
    (FormFieldType.RESUME_UPLOAD, re.compile(r"r[eé]sum[eé]|\bcv\b|curriculum", re.I)),
    (FormFieldType.FIRST_NAME, re.compile(r"first[\s_-]*name|given[\s_-]*name|\bfname\b", re.I)),
    (
        FormFieldType.LAST_NAME,
        re.compile(r"last[\s_-]*name|surname|family[\s_-]*name|\blname\b", re.I),
    ),
    (
        FormFieldType.FULL_NAME,
        re.compile(
            r"full[\s_-]*name|^\s*(your\s+)?name\s*$|candidate[\s_-]*name|legal[\s_-]*name"
            r"|^\s*name\b(?!.*(company|employer|school|university|reference|manager))",
            re.I,
        ),
    ),
    (FormFieldType.EMAIL, re.compile(r"e-?mail", re.I)),
    (
        FormFieldType.PHONE,
        re.compile(r"phone|mobile|contact[\s_-]*(no|number)|telephone|\bcell\b", re.I),
    ),
    (FormFieldType.LINKEDIN_URL, re.compile(r"linked[\s_-]*in", re.I)),
    (FormFieldType.GITHUB_URL, re.compile(r"git[\s_-]*hub", re.I)),
    (
        FormFieldType.PORTFOLIO_URL,
        re.compile(r"portfolio|personal[\s_-]*(web)?site|^\s*website|web[\s_-]*site\b|blog", re.I),
    ),
    (
        FormFieldType.CURRENT_COMPANY,
        re.compile(
            r"(current|present|most recent|latest|previous)[\s_-]*"
            r"(company|employer|organi[sz]ation)"
            r"|^\s*(company|employer)\s*(name)?\s*$|\borg\b",
            re.I,
        ),
    ),
    (
        FormFieldType.CURRENT_TITLE,
        re.compile(
            r"(current|present|most recent|latest)[\s_-]*"
            r"(job[\s_-]*)?(title|designation|role|position)"
            r"|^\s*designation\s*$|^\s*(job\s+)?title\s*$",
            re.I,
        ),
    ),
    (
        FormFieldType.YEARS_OF_EXPERIENCE,
        re.compile(
            r"^\s*(total|overall)?\s*(years\s+of\s+)?(total\s+|overall\s+|work\s+|professional\s+)?"
            r"experience\s*(\(?\s*in\s+years\s*\)?)?\s*\??\s*$"
            r"|total\s+(years\s+of\s+)?experience|overall\s+experience"
            r"|years\s+of\s+(total\s+|professional\s+|work\s+|overall\s+)?experience\s*\??\s*$"
            r"|how many years of (total |professional |work )?experience do you have\s*\??\s*$",
            re.I,
        ),
    ),
    (
        FormFieldType.NOTICE_PERIOD,
        re.compile(
            r"notice[\s_-]*period|how soon can you (join|start)|joining (time|date)"
            r"|earliest (start|joining)|available to (start|join)|when can you (start|join)",
            re.I,
        ),
    ),
    (
        FormFieldType.SALARY_EXPECTATION,
        re.compile(
            r"expected[\s_-]*(ctc|salary|compensation|package|pay)|salary[\s_-]*expectation"
            r"|desired[\s_-]*(salary|pay|compensation)|compensation expectation|\bectc\b",
            re.I,
        ),
    ),
    (
        FormFieldType.CURRENT_CTC,
        re.compile(
            r"current[\s_-]*(ctc|salary|compensation|package|pay)|present[\s_-]*ctc|\bcctc\b"
            r"|^\s*ctc\s*$",
            re.I,
        ),
    ),
    (
        FormFieldType.WORK_AUTHORIZATION,
        re.compile(
            r"authori[sz]ed to work|work authori[sz]ation|eligible to work|right to work"
            r"|legally (authori[sz]ed|eligible|permitted)|work permit",
            re.I,
        ),
    ),
    (FormFieldType.VISA_SPONSORSHIP, re.compile(r"sponsor|\bvisa\b", re.I)),
    (
        FormFieldType.CONSENT,
        re.compile(
            r"i (agree|accept|consent|acknowledge)|terms (and|&) conditions|privacy (policy|notice)"
            r"|data (processing|protection)|gdpr",
            re.I,
        ),
    ),
    (
        FormFieldType.ADDRESS,
        re.compile(
            r"^\s*(current\s+)?(city|location)\s*$|current[\s_-]*(city|location)"
            r"|where are you (currently )?(based|located)|^\s*address|city of residence"
            r"|^\s*location\b",
            re.I,
        ),
    ),
]

# Phrases that make a "location"/"experience" match unsafe to answer from the profile.
_NOT_PROFILE = re.compile(
    r"relocat|preferred|willing|commut|open to|comfortable|prefer|reference|referr", re.I
)

# Never answered by the LLM: legal / protected-category questions.
LEGAL_QUESTION = re.compile(
    r"authori[sz]|eligib|right to work|work permit|sponsor|\bvisa\b|citizen|immigration"
    r"|criminal|convict|felony|misdemeanou?r|arrest|offen[cs]e|background check"
    r"|disab|veteran|military|armed forces|gender|\bsex\b|\brace\b|ethnic|hispanic|latino"
    r"|sexual orientation|pronoun|religio|\bcaste\b|marital|pregnan|\bage\b|date of birth|\bdob\b"
    r"|terms|consent|privacy|agree|declar|certify|attest|signature",
    re.I,
)

PROFILE_FIELDS = frozenset(
    {
        FormFieldType.FULL_NAME,
        FormFieldType.FIRST_NAME,
        FormFieldType.LAST_NAME,
        FormFieldType.EMAIL,
        FormFieldType.PHONE,
        FormFieldType.ADDRESS,
        FormFieldType.LINKEDIN_URL,
        FormFieldType.PORTFOLIO_URL,
        FormFieldType.GITHUB_URL,
        FormFieldType.CURRENT_COMPANY,
        FormFieldType.CURRENT_TITLE,
        FormFieldType.YEARS_OF_EXPERIENCE,
    }
)
FORM_ANSWER_FIELDS = frozenset(
    {
        FormFieldType.WORK_AUTHORIZATION,
        FormFieldType.VISA_SPONSORSHIP,
        FormFieldType.NOTICE_PERIOD,
        FormFieldType.SALARY_EXPECTATION,
        FormFieldType.CURRENT_CTC,
        FormFieldType.CONSENT,
    }
)
UPLOAD_FIELDS = frozenset({FormFieldType.RESUME_UPLOAD, FormFieldType.COVER_LETTER_UPLOAD})


@dataclass(frozen=True)
class FieldHints:
    label: str = ""
    name: str = ""
    id: str = ""
    placeholder: str = ""
    aria_label: str = ""
    input_type: str = ""

    @property
    def display(self) -> str:
        return self.label or self.aria_label or self.placeholder or self.name or self.id


def _humanize(value: str) -> str:
    # "urls[LinkedIn]" / "first_name" / "phoneNumber" -> searchable words
    value = re.sub(r"([a-z])([A-Z])", r"\1 \2", value or "")
    return re.sub(r"[\[\]_.\-]+", " ", value)


def classify_field(hints: FieldHints) -> FormFieldType | None:
    """The known field these hints describe, or `None` for a custom question."""
    is_file = hints.input_type == "file"
    candidates = [hints.label, hints.aria_label, hints.placeholder]
    candidates += [_humanize(hints.name), _humanize(hints.id)]
    for text in candidates:
        text = (text or "").strip()
        if not text:
            continue
        for field, pattern in FIELD_PATTERNS:
            if (field in UPLOAD_FIELDS) != is_file:
                continue
            if pattern.search(text):
                if field in (FormFieldType.ADDRESS, FormFieldType.YEARS_OF_EXPERIENCE) and (
                    _NOT_PROFILE.search(text)
                ):
                    return None
                if field is FormFieldType.CONSENT and hints.input_type != "checkbox":
                    continue
                return field
    if is_file:
        return FormFieldType.RESUME_UPLOAD if not hints.label else None
    return None


def is_legal_question(text: str) -> bool:
    return bool(LEGAL_QUESTION.search(text or ""))


def total_years_of_experience(profile: CareerProfile, today: date | None = None) -> int | None:
    """Whole years covered by the profile's experience (overlaps counted once)."""
    today = today or date.today()
    spans = sorted(
        (exp.start_date, today if exp.is_current or exp.end_date is None else exp.end_date)
        for exp in profile.experience
    )
    if not spans:
        return None
    days = 0
    current_start, current_end = spans[0]
    for start, end in spans[1:]:
        if start <= current_end:
            current_end = max(current_end, end)
        else:
            days += (current_end - current_start).days
            current_start, current_end = start, end
    days += (current_end - current_start).days
    return max(days // 365, 0)


def _github_url(profile: CareerProfile) -> str | None:
    for repo in profile.github_repositories:
        owner = repo.full_name.split("/", 1)[0]
        if owner:
            return f"https://github.com/{owner}"
    portfolio = profile.personal_info.portfolio_url or ""
    return portfolio if "github.com" in portfolio else None


def _yes_no(value: bool | None) -> str | None:
    return None if value is None else ("Yes" if value else "No")


def profile_values(
    profile: CareerProfile, options: FormFillOptions
) -> dict[FormFieldType, str | None]:
    info = profile.personal_info
    first_name, _, rest = info.full_name.strip().partition(" ")
    latest = max(profile.experience, key=lambda exp: (exp.is_current, exp.start_date), default=None)
    years = total_years_of_experience(profile)
    return {
        FormFieldType.FULL_NAME: info.full_name,
        FormFieldType.FIRST_NAME: first_name,
        FormFieldType.LAST_NAME: rest.strip() or None,
        FormFieldType.EMAIL: info.email,
        FormFieldType.PHONE: info.phone,
        FormFieldType.ADDRESS: info.location,
        FormFieldType.LINKEDIN_URL: info.linkedin_url,
        FormFieldType.PORTFOLIO_URL: info.portfolio_url,
        FormFieldType.GITHUB_URL: options.github_url or _github_url(profile),
        FormFieldType.CURRENT_COMPANY: latest.company_name if latest else None,
        FormFieldType.CURRENT_TITLE: latest.title if latest else None,
        FormFieldType.YEARS_OF_EXPERIENCE: options.years_of_experience
        or (str(years) if years is not None else None),
        FormFieldType.WORK_AUTHORIZATION: options.work_authorization,
        FormFieldType.VISA_SPONSORSHIP: _yes_no(options.visa_sponsorship_required),
        FormFieldType.NOTICE_PERIOD: options.notice_period,
        FormFieldType.SALARY_EXPECTATION: options.expected_ctc or options.salary_expectation,
        FormFieldType.CURRENT_CTC: options.current_ctc,
        FormFieldType.CONSENT: _yes_no(options.accept_terms) if options.accept_terms else None,
    }


def yes_no_value(field: FormFieldType, options: FormFillOptions) -> str | None:
    """A Yes/No answer for Yes/No-style versions of known questions."""
    if field is FormFieldType.WORK_AUTHORIZATION:
        return _yes_no(options.authorized_to_work)
    if field is FormFieldType.VISA_SPONSORSHIP:
        return _yes_no(options.visa_sponsorship_required)
    if field is FormFieldType.CONSENT:
        return "Yes" if options.accept_terms else None
    return None
