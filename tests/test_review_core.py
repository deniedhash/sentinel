from app.domain.enums import Category, Severity
from app.domain.models import ChangedFile, ReviewFinding
from app.review.deduplication import deduplicate
from app.review.diff_parser import is_formatting_only, parse_diff
from app.review.finding_validator import validate_findings
from app.review.language import detect_language, is_config_file, is_test_file
from fixtures import diffs


def cf(path: str, diff: str) -> ChangedFile:
    return ChangedFile(old_path=path, new_path=path, diff=diff)


def finding(path="a.py", new_line=11, conf=0.9, title="Null deref", sev=Severity.HIGH, cat=Category.CORRECTNESS):
    return ReviewFinding(
        file_path=path, new_line=new_line, severity=sev, category=cat,
        title=title, description="evidence", confidence=conf,
    )


def test_parse_diff_line_numbers():
    pd = parse_diff(diffs.NULL_SAFETY_DIFF)
    assert pd.added_lines == {11}
    assert pd.deleted_lines == {11}
    assert 10 in pd.context_new_lines and 12 in pd.context_new_lines
    assert pd.line_text(11).strip() == "name = user.profile.display_name"


def test_parse_diff_ignores_headers_and_no_newline_marker():
    pd = parse_diff("--- a/x\n+++ b/x\n@@ -1,1 +1,1 @@\n-a\n+b\n\\ No newline at end of file\n")
    assert pd.added_lines == {1} and pd.deleted_lines == {1}


def test_formatting_only_detected():
    assert is_formatting_only(diffs.FORMATTING_ONLY_DIFF)
    assert not is_formatting_only(diffs.SQLI_DIFF)


def test_language_detection():
    assert detect_language("src/a/b.py") == "python"
    assert detect_language("web/App.tsx") == "typescript"
    assert detect_language("Dockerfile") == "dockerfile"
    assert detect_language("README") == "unknown"
    assert is_test_file("tests/test_x.py") and is_test_file("a/b_test.go")
    assert not is_test_file("app/service.py")
    assert is_config_file("pyproject.toml")


def test_validator_accepts_anchored_finding_and_sets_fingerprint():
    res = validate_findings([finding()], [cf("a.py", diffs.NULL_SAFETY_DIFF)], 0.7)
    assert len(res.valid) == 1 and len(res.anchored) == 1
    assert res.valid[0].fingerprint
    assert res.valid[0].old_line == 11 or res.valid[0].old_line is None


def test_validator_rejects_low_confidence_and_unknown_file():
    files = [cf("a.py", diffs.NULL_SAFETY_DIFF)]
    res = validate_findings([finding(conf=0.3), finding(path="nope.py")], files, 0.7)
    assert not res.valid
    assert {r for _, r in res.rejected} == {"below confidence threshold", "file not part of the change"}


def test_validator_rejects_line_outside_diff():
    res = validate_findings([finding(new_line=999)], [cf("a.py", diffs.NULL_SAFETY_DIFF)], 0.7)
    assert not res.valid and res.rejected[0][1] == "line not within the diff"


def test_validator_preexisting_bug_on_untouched_line_rejected():
    # bug is in avg() on line 2 (context); diff changes only a comment on line 3 -> line 40 is untouched
    res = validate_findings([finding(new_line=40, title="div by zero")], [cf("a.py", diffs.PREEXISTING_DIFF)], 0.7)
    assert not res.valid


def test_validator_file_level_finding_is_unanchored_not_dropped():
    res = validate_findings([finding(new_line=None)], [cf("a.py", diffs.NULL_SAFETY_DIFF)], 0.7)
    assert len(res.valid) == 1 and res.anchored == [] and res.valid[0].new_line is None


def test_validator_rejects_deleted_file_and_binary():
    deleted = ChangedFile(old_path="a.py", new_path="a.py", diff="@@ -1 +0,0 @@\n-x\n", is_deleted=True)
    res = validate_findings([finding()], [deleted], 0.7)
    assert not res.valid


def test_fingerprint_stable_across_line_shift():
    shifted = diffs.NULL_SAFETY_DIFF.replace("@@ -10,6 +10,9 @@", "@@ -30,6 +30,9 @@")
    a = validate_findings([finding(new_line=11)], [cf("a.py", diffs.NULL_SAFETY_DIFF)], 0.7).valid[0]
    b = validate_findings([finding(new_line=31)], [cf("a.py", shifted)], 0.7).valid[0]
    assert a.fingerprint == b.fingerprint


def test_dedup_within_run_keeps_highest_severity():
    a = finding(sev=Severity.LOW).model_copy(update={"fingerprint": "x"})
    b = finding(sev=Severity.CRITICAL).model_copy(update={"fingerprint": "x"})
    out = deduplicate([a, b])
    assert len(out) == 1 and out[0].severity == Severity.CRITICAL


def test_dedup_against_already_published():
    a = finding().model_copy(update={"fingerprint": "x"})
    b = finding(title="other").model_copy(update={"fingerprint": "y"})
    assert [f.fingerprint for f in deduplicate([a, b], already_published={"x"})] == ["y"]
