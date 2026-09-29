"""Tests for CV ↔ job keyword matching."""
import pytest

from swissjobhunter.matching import (
    DEFAULT_SKILLS,
    build_skills,
    extract_jd_requirements,
    find_skills,
    score_job,
)

JD = (
    "We are hiring a backend engineer. Requirements: Python, Kubernetes, AWS and "
    "PostgreSQL experience. Fluent German (Deutsch) is required, French is a plus. "
) * 3


def test_vocabulary_matches_symbols_and_synonyms():
    found = find_skills("C++, C#, Node.js, CI/CD, k8s, Deutsch, ASP.NET", DEFAULT_SKILLS)
    assert {"c++", "c#", "node.js", "ci/cd", "kubernetes", "german", ".net"} <= set(found)


@pytest.mark.parametrize("text", ["You will excel in a fast team", "digital", "scalable APIs",
                                  "javascript only"])
def test_vocabulary_avoids_false_positives(text):
    found = find_skills(text, DEFAULT_SKILLS)
    assert not ({"ms office/excel", "git", "scala", "java"} & set(found))


def test_score_is_the_weighted_share_of_jd_skills_the_cv_covers():
    skills = build_skills()
    cv = find_skills("Python developer with AWS and PostgreSQL; German C1", skills)
    result = score_job(cv, "Backend Engineer", JD, skills)

    assert result.basis == "description"
    assert set(result.matched_skills) == {"python", "aws", "postgresql", "german"}
    assert set(result.missing_skills) == {"kubernetes", "french"}
    assert result.score == pytest.approx(4 / 6, abs=1e-3)
    assert result.languages_required == ["german", "french"]


def test_caller_weights_change_the_score():
    skills = build_skills([{"keyword": "kubernetes", "weight": 3.0}])
    cv = find_skills("Python developer with AWS and PostgreSQL; German C1", skills)
    result = score_job(cv, "Backend Engineer", JD, skills)
    assert result.score == pytest.approx(4 / 8, abs=1e-3)  # kubernetes now weighs 3


def test_caller_skills_extend_the_vocabulary():
    skills = build_skills([{"keyword": "Sparse4D", "weight": 2}])
    assert "sparse4d" in find_skills("experience with sparse4d models", skills)


def test_stub_descriptions_are_scored_on_the_title_and_flagged():
    skills = build_skills()
    result = score_job(find_skills("python", skills), "Python Developer", "short", skills)
    assert result.basis == "title"
    assert result.score == 1.0
    assert "title only" in result.explanation


def test_no_skills_in_a_stub_asks_for_details():
    result = score_job({}, "Sachbearbeiter", "", build_skills())
    assert result.score == 0.0
    assert "get_job_details" in result.explanation


def test_extract_requirements_drops_boilerplate_without_duplicating():
    jd = "\n".join([
        "About us", "We are a great company.", "",
        "Responsibilities", "Build services.", "Own the platform.",
        "Requirements", "Python and Kubernetes.", "German fluent.",
        "What we offer", "Free coffee.", "Gym.",
    ] + ["filler"] * 20)
    jd = jd.replace("Build services.", "Build services. " + "x" * 200)
    out = extract_jd_requirements(jd)
    assert "Free coffee" not in out and "great company" not in out
    assert out.count("Python and Kubernetes") == 1
