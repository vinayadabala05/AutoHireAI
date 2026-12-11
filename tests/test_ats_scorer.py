from app.ats.keywords import canonical, find_keywords
from app.ats.scorer import AtsScorer, JobSpec, detect_sections, parseability_issues, title_score
from app.intelligence.models import JobPostingInput
from app.resume.formatter import to_markdown
from app.resume.renderer import to_html
from tests.ats_fixtures import STRETCH_JD, generated_resume, stretch_job
from tests.resume_fixtures import sample_career_profile


def test_synonyms_normalise_to_one_keyword() -> None:
    assert canonical("js") == "JavaScript"
    assert canonical("K8s") == "Kubernetes"
    assert canonical("postgres") == "PostgreSQL"
    found = find_keywords("JS and JavaScript, k8s, Kubernetes, Golang")
    assert found["JavaScript"] == 2
    assert found["Kubernetes"] == 2
    assert "Go" in found


def test_ordinary_words_are_not_skills() -> None:
    found = find_keywords("We go to market fast and express interest in the spring.")
    assert "Go" not in found and "Express" not in found and "Spring Boot" not in found


def test_required_and_preferred_split() -> None:
    spec = JobSpec.from_job(stretch_job())
    assert "Kafka" in spec.preferred_text and "Terraform" in spec.preferred_text
    assert "Redis" in spec.required_text


async def test_sample_jd_report() -> None:
    job = stretch_job()
    profile = sample_career_profile()
    report = AtsScorer().score(await generated_resume(job), job, profile=profile)

    assert 0 <= report.score <= 100
    assert {"Python", "FastAPI", "PostgreSQL", "Docker", "AWS"} <= set(report.matched_keywords)
    assert {"Kubernetes", "Redis", "Kafka", "Terraform"} <= set(report.missing_from_profile)
    assert report.missing_on_resume == []
    by_name = {k.keyword: k for k in report.keywords}
    assert by_name["Redis"].importance == "required"
    assert by_name["Kafka"].importance == "preferred"
    assert by_name["Redis"].weight > by_name["Kafka"].weight
    assert report.breakdown.job_title == 85.0  # "Backend Engineer" without "Senior"
    assert report.required_years == 4.0 and report.candidate_years and report.candidate_years > 4
    assert report.required_education == "Bachelor's" and report.breakdown.education == 100
    assert report.breakdown.sections == 100
    assert "Communication" in report.missing_soft_skills
    assert any("Kubernetes" in fix for fix in report.fixes)


def test_have_it_but_not_on_resume_is_split_out() -> None:
    profile = sample_career_profile()  # has TensorFlow in a project
    job = JobPostingInput(title="Engineer", description="Requirements: TensorFlow, Rust")
    report = AtsScorer().score("## Summary\nEngineer.\njordan@example.com", job, profile=profile)
    assert report.missing_on_resume == ["TensorFlow"]
    assert report.missing_from_profile == ["Rust"]


def test_without_profile_missing_split_is_unknown() -> None:
    report = AtsScorer().score("## Skills\n- Python\njordan@example.com", STRETCH_JD)
    assert report.missing_on_resume == [] and report.missing_from_profile == []
    assert "Redis" in report.missing_keywords


def test_keyword_repeated_in_jd_needs_two_mentions_for_full_credit() -> None:
    jd = "Python. Python. Python services."
    once = AtsScorer().score("Python", jd).breakdown.hard_skills
    twice = AtsScorer().score("Python and more Python", jd).breakdown.hard_skills
    assert once < twice == 100


def test_title_score_levels() -> None:
    assert title_score("Senior Backend Engineer", "Senior Backend Engineer at X") == 100
    assert title_score("Senior Backend Engineer, Payments", "Backend Engineer") == 85
    assert title_score("Backend Engineer", "Frontend Engineer") < 85


def test_detect_sections_recognises_standard_headings_only() -> None:
    text = "# Name\n## Professional Summary\n## Work Experience\n## My Journey\nSKILLS\n"
    assert detect_sections(text) == ["Summary", "Experience", "Skills"]


def test_parseability_flags_layout_problems() -> None:
    html = (
        '<html><head><style>body{font-family:"Comic Sans MS"} .c{column-count:2}</style>'
        "</head><body><header>a@b.co</header><table><tr><td>x</td></tr></table>"
        '<img src="x.png"></body></html>'
    )
    issues, penalty = parseability_issues("| a | b |\n| c | d |\nJan 2020 and 01/2021", html)
    joined = " ".join(issues)
    for needle in ("email", "table", "Multi-column", "header/footer", "fonts", "Dates"):
        assert needle in joined
    assert penalty >= 100


async def test_rendered_resume_template_is_ats_safe() -> None:
    from app.autopilot.documents import _PRINT_CSS

    document = await generated_resume(stretch_job())
    html = to_html(document, markdown=to_markdown(document)).replace(
        "</head>", f"<style>{_PRINT_CSS}</style></head>"
    )
    issues, penalty = parseability_issues(to_markdown(document), html)
    assert issues == [] and penalty == 0
