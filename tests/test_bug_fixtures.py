"""Known-bug fixtures through validation: a finding on the buggy added line is anchored inline;
the same finding pointed at pre-existing code is rejected. (LLM quality itself is not tested here.)"""
import pytest

from app.core.security import SecretBox
from app.domain.enums import Category, Severity
from app.domain.models import ChangedFile, ReviewFinding
from app.review.diff_parser import parse_diff
from app.review.finding_validator import validate_findings
from fixtures import diffs

CASES = [
    ("null-safety", diffs.NULL_SAFETY_DIFF, Category.CORRECTNESS),
    ("sql-injection", diffs.SQLI_DIFF, Category.SECURITY),
    ("n-plus-one", diffs.N_PLUS_ONE_DIFF, Category.DATABASE),
    ("missing-authz", diffs.MISSING_AUTHZ_DIFF, Category.SECURITY),
    ("transaction", diffs.TRANSACTION_DIFF, Category.DATABASE),
]


@pytest.mark.parametrize("name,diff,cat", CASES)
def test_finding_on_added_line_is_anchored(name, diff, cat):
    line = min(parse_diff(diff).added_lines)
    f = ReviewFinding(file_path="x.py", new_line=line, severity=Severity.HIGH, category=cat, title=name,
                      description="evidence", confidence=0.9)
    res = validate_findings([f], [ChangedFile(old_path="x.py", new_path="x.py", diff=diff)], 0.7)
    assert len(res.anchored) == 1 and res.anchored[0].new_line == line


def test_preexisting_bug_in_untouched_code_rejected():
    """avg() divides by len(xs) unguarded, but the diff only edits a comment."""
    d = diffs.PREEXISTING_DIFF
    assert 2 not in parse_diff(d).added_lines
    f = ReviewFinding(file_path="x.py", new_line=500, severity=Severity.HIGH, category=Category.CORRECTNESS,
                      title="div by zero", description="d", confidence=0.95)
    assert not validate_findings([f], [ChangedFile(old_path="x.py", new_path="x.py", diff=d)], 0.7).valid


def test_secretbox_roundtrip_and_no_plaintext():
    from cryptography.fernet import Fernet
    box = SecretBox(Fernet.generate_key().decode())
    token = box.encrypt("glpat-supersecret")
    assert "glpat" not in token and box.decrypt(token) == "glpat-supersecret"
    with pytest.raises(ValueError):
        SecretBox(Fernet.generate_key().decode()).decrypt(token)
    with pytest.raises(ValueError):
        SecretBox("")
