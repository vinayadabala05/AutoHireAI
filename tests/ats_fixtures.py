"""Shared sample jobs and helpers for the ATS tests (no network, no real LLM)."""

from app.autopilot.blueprint import BlueprintBuilder
from app.job_discovery.models import DiscoveredJob
from app.resume.generator import ResumeGenerator
from app.resume.models import ResumeDocument
from tests.job_discovery_fixtures import sample_job
from tests.resume_fixtures import make_llm_service, sample_career_profile

# A posting the sample profile (tests.resume_fixtures) genuinely fits.
FITTING_JD = """We're hiring a Backend Engineer to build our market data APIs.

Requirements:
- 3+ years building backend services in Python
- FastAPI, PostgreSQL and Docker in production
- Experience deploying on AWS

Nice to have:
- TensorFlow
"""

# A posting asking for several things the sample profile doesn't have.
STRETCH_JD = """We are hiring a Senior Backend Engineer to build our payments APIs.

Requirements:
- 4+ years of experience building backend services in Python (JS is a bonus)
- FastAPI, PostgreSQL and Redis
- Docker and k8s in production on AWS
- Clear communication with product teams
- Bachelor's degree in Computer Science or equivalent experience

Nice to have:
- Kafka
- Terraform
"""


def fitting_job() -> DiscoveredJob:
    return sample_job(
        title="Backend Engineer", description=FITTING_JD, requirements=[], skills=["Python"]
    )


def stretch_job() -> DiscoveredJob:
    return sample_job(
        title="Senior Backend Engineer", description=STRETCH_JD, requirements=[], skills=[]
    )


async def generated_resume(job: DiscoveredJob) -> ResumeDocument:
    profile = sample_career_profile()
    blueprint = BlueprintBuilder().build(job, profile)
    return await ResumeGenerator(make_llm_service([])).generate(
        blueprint, profile, job_title=job.title, enhance_with_llm=False
    )
