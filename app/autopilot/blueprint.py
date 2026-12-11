"""Per-job `ResumeBlueprint`s, built from a `CareerProfile`.

Closes the gap Sprint 8's docs call out explicitly ("no adapter between
`CareerProfile` and `CareerContext` exists upstream yet"): the resume and
cover-letter generators need a `ResumeBlueprint`, which `ResumePlanner`
(Sprint 3) only produces from a `CareerContext` + `JobPostingInput`. These
two pure converters supply both, so every job gets its own tailored
blueprint without touching the database.
"""

from datetime import date

from app.career_profile.models import CareerProfile, ExperienceProfile, ProjectProfile
from app.intelligence.models import (
    CareerContext,
    CertificateInput,
    ExperienceInput,
    JobPostingInput,
    ProjectInput,
    ResumeBlueprint,
    SkillInput,
)
from app.intelligence.resume_planner import ResumePlanner
from app.job_discovery.models import DiscoveredJob

_DAYS_PER_YEAR = 365.25


def to_career_context(profile: CareerProfile, today: date | None = None) -> CareerContext:
    today = today or date.today()
    return CareerContext(
        user_id=profile.user_id,
        full_name=profile.personal_info.full_name,
        skills=[
            SkillInput(name=skill.name, years_experience=skill.years_experience)
            for skill in profile.skills
        ],
        projects=[_to_project_input(project) for project in profile.projects],
        experiences=[_to_experience_input(exp, today) for exp in profile.experience],
        certificates=[CertificateInput(name=cert.name) for cert in profile.certificates],
    )


def to_job_posting(job: DiscoveredJob) -> JobPostingInput:
    return JobPostingInput(
        title=job.title,
        description=job.description,
        requirements=list(job.requirements),
    )


class BlueprintBuilder:
    def __init__(self, planner: ResumePlanner | None = None) -> None:
        self._planner = planner or ResumePlanner()

    def build(self, job: DiscoveredJob, profile: CareerProfile) -> ResumeBlueprint:
        return self._planner.plan(to_job_posting(job), to_career_context(profile))


def _to_project_input(project: ProjectProfile) -> ProjectInput:
    return ProjectInput(
        name=project.name,
        description=project.description or "",
        technologies=list(project.technologies),
        achievements=list(project.achievements),
        priority=project.priority.value,
        is_ongoing=project.end_date is None,
    )


def _to_experience_input(experience: ExperienceProfile, today: date) -> ExperienceInput:
    years_ago_ended = 0.0
    if not experience.is_current and experience.end_date is not None:
        years_ago_ended = max(0.0, (today - experience.end_date).days / _DAYS_PER_YEAR)
    return ExperienceInput(
        title=experience.title,
        company_name=experience.company_name,
        description=experience.description or "",
        technologies=list(experience.technologies),
        achievements=list(experience.achievements),
        is_current=experience.is_current,
        years_ago_ended=years_ago_ended,
    )
