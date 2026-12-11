"""Keyword detection and synonym normalisation for ATS scoring.

The vocabulary of `app.intelligence.keyword_extractor` is the shared list
(languages, frameworks, cloud, devops, databases, tools, AI/ML, soft skills).
ATS checkers also look for terms that vocabulary doesn't
carry (REST, GraphQL, Kafka, microservices...) and accept more spellings
(JS / JavaScript, k8s / Kubernetes, Postgres / PostgreSQL), so this module
extends that vocabulary with extra terms and spellings, using the same
alnum-boundary matching. Every match is reported under one canonical name,
so "JS" in a job post and "JavaScript" on a resume count as the same skill.
"""

import re
from functools import lru_cache

from app.intelligence import keyword_extractor

# canonical -> (category, extra spellings). Terms already in the shared
# vocabulary may appear here only to add spellings; their category there wins.
_EXTRA_TERMS: dict[str, tuple[str, list[str]]] = {
    # spellings for shared-vocabulary terms
    "JavaScript": ("programming_languages", ["JS", "ECMAScript", "ES6"]),
    "TypeScript": ("programming_languages", ["TS"]),
    "Kubernetes": ("devops", ["K8s", "k8s"]),
    "PostgreSQL": ("databases", ["Postgres", "Postgre SQL", "psql"]),
    "Go": ("programming_languages", ["Golang"]),
    "GCP": ("cloud", ["Google Cloud", "Google Cloud Platform"]),
    "AWS": ("cloud", ["Amazon Web Services"]),
    "Machine Learning": ("ai_ml", ["ML"]),
    "CI/CD": ("devops", ["CI / CD", "continuous integration", "continuous delivery"]),
    "C#": ("programming_languages", ["CSharp", "C Sharp"]),
    "C++": ("programming_languages", ["CPP"]),
    # terms the shared vocabulary doesn't have
    "Node.js": ("frameworks", ["Node", "NodeJS", "Node JS"]),
    "REST": ("frameworks", ["RESTful", "REST API", "REST APIs"]),
    "GraphQL": ("frameworks", []),
    "gRPC": ("frameworks", []),
    "Microservices": ("frameworks", ["microservice", "micro-services"]),
    "Redux": ("frameworks", []),
    "HTML": ("programming_languages", ["HTML5"]),
    "CSS": ("programming_languages", ["CSS3"]),
    "Tailwind": ("frameworks", ["TailwindCSS", "Tailwind CSS"]),
    "Celery": ("frameworks", []),
    "SQLAlchemy": ("frameworks", []),
    "Pydantic": ("frameworks", []),
    "pytest": ("tools", []),
    "Kafka": ("databases", ["Apache Kafka"]),
    "RabbitMQ": ("databases", []),
    "Spark": ("ai_ml", ["Apache Spark", "PySpark"]),
    "Airflow": ("devops", ["Apache Airflow"]),
    "Snowflake": ("databases", []),
    "BigQuery": ("databases", []),
    "Databricks": ("ai_ml", []),
    "dbt": ("ai_ml", []),
    "Lambda": ("cloud", ["AWS Lambda"]),
    "S3": ("cloud", ["Amazon S3"]),
    "EC2": ("cloud", []),
    "Serverless": ("cloud", []),
    "Datadog": ("devops", []),
    "OpenTelemetry": ("devops", []),
    "Observability": ("devops", []),
    "LangChain": ("ai_ml", []),
    "RAG": ("ai_ml", ["retrieval-augmented generation", "retrieval augmented generation"]),
    "Distributed Systems": ("frameworks", ["distributed system"]),
    "System Design": ("frameworks", []),
    "Data Structures": ("frameworks", []),
    "Algorithms": ("frameworks", []),
    "Unit Testing": ("tools", ["unit tests", "unit test"]),
    "TDD": ("tools", ["test-driven development", "test driven development"]),
    "Agile": ("tools", []),
    "Scrum": ("tools", []),
    "ETL": ("databases", []),
    "Data Pipelines": ("databases", ["data pipeline"]),
    "API Design": ("frameworks", []),
}

_CATEGORY_LABELS: dict[str, str] = {
    "programming_languages": "Languages",
    "frameworks": "Frameworks & Concepts",
    "cloud": "Cloud",
    "devops": "DevOps",
    "databases": "Data & Messaging",
    "tools": "Tools & Practices",
    "operating_systems": "Operating Systems",
    "ai_ml": "AI/ML & Data",
    "soft_skills": "Soft Skills",
}
CATEGORY_ORDER = list(_CATEGORY_LABELS)


def category_label(category: str) -> str:
    return _CATEGORY_LABELS.get(category, "Other")


# Spellings that are also ordinary English words ("go to market", "express
# interest", "spring 2024") or too short to match safely are matched with
# their exact capitalisation only.
_CASE_SENSITIVE = {
    "go",
    "r",
    "ml",
    "ts",
    "js",
    "s3",
    "ec2",
    "rag",
    "etl",
    "tdd",
    "cpp",
    "node",
    "express",
    "spring",
    "swift",
    "rust",
    "ruby",
    "oracle",
    "slack",
    "notion",
    "windows",
    "helm",
    "spark",
    "lambda",
    "rails",
    "vue",
    "keras",
    "transformers",
}
# Too generic to treat as hard skills in an ATS keyword comparison.
_IGNORED = {"Research", "Publications"}


def _compile(term: str) -> re.Pattern[str]:
    escaped = re.escape(term).replace(r"\ ", r"[\s\-]+")
    prefix = r"(?<![A-Za-z0-9])" if term[0].isalnum() else ""
    suffix = r"(?![A-Za-z0-9+#])" if term[-1].isalnum() else ""
    flags = 0 if term.lower() in _CASE_SENSITIVE else re.IGNORECASE
    return re.compile(prefix + escaped + suffix, flags)


class _Term:
    __slots__ = ("canonical", "category", "patterns", "spellings")

    def __init__(self, canonical: str, category: str, spellings: list[str]) -> None:
        self.canonical = canonical
        self.category = category
        unique = list(dict.fromkeys([canonical, *spellings]))
        self.spellings = {" ".join(s.lower().split()) for s in unique}
        self.patterns = [_compile(s) for s in unique]


@lru_cache(maxsize=1)
def _terms() -> tuple[_Term, ...]:
    vocabulary: dict[str, dict[str, list[str]]] = keyword_extractor._VOCABULARY
    terms: dict[str, _Term] = {}
    for category, entries in vocabulary.items():
        for name, aliases in entries.items():
            if name in _IGNORED:
                continue
            extra = _EXTRA_TERMS.get(name, (category, []))[1]
            terms[name.lower()] = _Term(name, category, [*aliases, *extra])
    for name, (category, spellings) in _EXTRA_TERMS.items():
        if name.lower() not in terms:
            terms[name.lower()] = _Term(name, category, spellings)
    return tuple(terms.values())


def canonical(name: str) -> str:
    """Canonical spelling of a skill name if it is a known term, else the name tidied."""
    cleaned = " ".join(name.split())
    key = cleaned.lower()
    for term in _terms():
        if key in term.spellings:
            return term.canonical
    return cleaned


def category_of(name: str) -> str | None:
    key = canonical(name).lower()
    for term in _terms():
        if term.canonical.lower() == key:
            return term.category
    return None


def is_soft(name: str) -> bool:
    return category_of(name) == "soft_skills"


def find_keywords(text: str, include_soft: bool = True) -> dict[str, int]:
    """Canonical keyword -> occurrence count in `text` (all spellings combined)."""
    found: dict[str, int] = {}
    for term in _terms():
        if not include_soft and term.category == "soft_skills":
            continue
        spans: set[tuple[int, int]] = set()
        for pattern in term.patterns:
            spans.update(m.span() for m in pattern.finditer(text))
        if spans:
            found[term.canonical] = _non_overlapping(spans)
    return found


def count_phrase(text: str, phrase: str) -> int:
    """Occurrences of an arbitrary phrase (used for job skills outside the vocabulary)."""
    key = canonical(phrase)
    for term in _terms():
        if term.canonical == key:
            spans: set[tuple[int, int]] = set()
            for pattern in term.patterns:
                spans.update(m.span() for m in pattern.finditer(text))
            return _non_overlapping(spans)
    return len(_compile(phrase).findall(text))


def _non_overlapping(spans: set[tuple[int, int]]) -> int:
    count, end = 0, -1
    for start, stop in sorted(spans):
        if start >= end:
            count += 1
            end = stop
    return count
