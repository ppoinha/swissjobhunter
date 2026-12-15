"""Tests for CV profile storage."""
import pytest

from swissjobhunter import cv

U = 1  # a user id; CV storage is plain files per user and needs no user row

CV_TEXT = "Jane Doe — Senior Data Engineer. Python, Spark, Airflow, AWS. German C1, English C2."


def test_save_load_and_list():
    info = cv.save_cv(U, CV_TEXT, "Data Engineering")
    assert info.name == "data-engineering"
    assert cv.load_cv(U, "data-engineering") == ("data-engineering", CV_TEXT)
    assert [i.name for i in cv.list_cvs(U)] == ["data-engineering"]


def test_default_profile_name():
    cv.save_cv(U, CV_TEXT)
    assert cv.load_cv(U, None)[0] == "default"


def test_unknown_profile_names_the_available_ones():
    cv.save_cv(U, CV_TEXT, "backend")
    with pytest.raises(cv.CVError, match="backend"):
        cv.load_cv(U, "frontend")


def test_inline_text_wins_over_saved_profile():
    cv.save_cv(U, CV_TEXT)
    other = "Someone else entirely, a chef with ten years of experience in kitchens."
    assert cv.resolve_cv(U, other, "default") == (None, other)


@pytest.mark.parametrize("blank", [None, "", "   "])
def test_blank_name_means_default(blank):
    assert cv.normalize_name(blank) == "default"


def test_names_cannot_escape_the_cv_directory():
    assert cv.normalize_name("../../etc/passwd") == "etc-passwd"
    with pytest.raises(cv.CVError):
        cv.normalize_name("x" * 100)


def test_rejects_a_too_short_cv():
    with pytest.raises(cv.CVError):
        cv.save_cv(U, "too short")


def test_reads_markdown_files_dropped_into_the_volume(isolated_data):
    folder = isolated_data / "users" / str(U) / "cvs"
    folder.mkdir(parents=True)
    (folder / "manual.md").write_text("# Me\n" + CV_TEXT, encoding="utf-8")
    assert cv.load_cv(U, "manual")[1].startswith("# Me")


def test_each_user_has_their_own_folder():
    cv.save_cv(1, CV_TEXT, "main")
    assert cv.list_cvs(2) == []
    with pytest.raises(cv.CVError, match="available: none"):
        cv.load_cv(2, "main")
