from app.ats.humanizer import Humanizer

ROBOTIC = """# Jane
## Summary
Results-driven engineer passionate about cutting-edge, robust, innovative systems \
— in today's fast-paced world.

## Experience
### Engineer — Acme
Jan 2020 – Present
- Spearheaded a robust migration, resulting in 40% savings.
- Spearheaded the API redesign, resulting in 30% faster calls.
- Spearheaded the testing effort, resulting in 20% fewer bugs.
- Spearheaded the hiring process, resulting in 10% more hires.
- Spearheaded the docs refresh, resulting in 50% fewer tickets.

## Skills
- **Languages:** Python
"""

PLAIN = """# Jane
## Summary
Backend engineer who has spent five years on Python services and the databases behind them.

## Experience
### Engineer — Acme
Jan 2020 – Present
- Moved billing off the old monolith.
- Rewrote the slowest API endpoints; median latency fell by 40%.
- Set up nightly integration tests, which caught two schema bugs before release.
"""


def test_robotic_text_scores_low_with_flags() -> None:
    report = Humanizer().check(ROBOTIC)
    kinds = {f.kind for f in report.flags}
    assert {"ai_phrase", "repeated_opening", "formulaic_structure", "adjectives"} <= kinds
    assert "spearheaded" in report.phrase_hits
    assert report.score < 50


def test_plain_text_scores_high() -> None:
    report = Humanizer().check(PLAIN)
    assert report.score >= 90, report.flags


def test_skills_and_headings_are_not_prose() -> None:
    report = Humanizer().check("## Skills\n- **Tools:** robust, dynamic, innovative\n")
    assert report.flags == [] and report.score == 100


def test_cleanup_replaces_stock_words_without_adding_facts() -> None:
    cleaned = Humanizer().cleanup(
        "Spearheaded a robust migration — leveraged Python seamlessly to cut costs by 40%."
    )
    assert cleaned == "Led a reliable migration, used Python to cut costs by 40%."


def test_no_invisible_characters_or_homoglyphs() -> None:
    cleaned = Humanizer().cleanup("Utilized cutting-edge tooling.")
    assert cleaned.isascii()
    assert cleaned == "Used modern tooling."
