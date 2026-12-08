import hashlib
import re
from dataclasses import dataclass, field

from app.domain.models import ChangedFile, ReviewFinding
from app.review.diff_parser import ParsedDiff, parse_diff


@dataclass
class ValidationResult:
    valid: list[ReviewFinding] = field(default_factory=list)
    anchored: list[ReviewFinding] = field(default_factory=list)  # subset of valid with a diff-valid line
    rejected: list[tuple[ReviewFinding, str]] = field(default_factory=list)


def compute_fingerprint(f: ReviewFinding, line_text: str | None = None) -> str:
    """Stable across rebases/line shifts: path + category + normalized title +
    normalized code of the anchor line (falls back to title only)."""
    title = re.sub(r"\W+", " ", f.title.lower()).strip()
    code = "".join((line_text or "").split())
    raw = f"{f.file_path}|{f.category}|{title}|{code}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def validate_findings(
    findings: list[ReviewFinding],
    files: list[ChangedFile],
    confidence_threshold: float,
) -> ValidationResult:
    """Reject findings on unknown files, below threshold, with no description, or pointing at a
    line outside the diff. Findings with no line at all (file-level / cross-cutting) are kept
    un-anchored: they go into the summary, never inline."""
    by_path = {f.path: f for f in files if not f.is_deleted and not f.is_binary}
    parsed: dict[str, ParsedDiff] = {}
    result = ValidationResult()
    for f in findings:
        if f.confidence < confidence_threshold:
            result.rejected.append((f, "below confidence threshold"))
            continue
        changed = by_path.get(f.file_path)
        if changed is None:
            result.rejected.append((f, "file not part of the change"))
            continue
        if not f.description.strip() or not f.title.strip():
            result.rejected.append((f, "missing title/description"))
            continue
        pd = parsed.setdefault(f.file_path, parse_diff(changed.diff))
        if f.new_line is not None and f.new_line not in pd.commentable_new_lines:
            # A line outside every hunk is either hallucinated or an unchanged (pre-existing) line.
            result.rejected.append((f, "line not within the diff"))
            continue
        anchor_ok = f.new_line is not None
        line_text = pd.line_text(f.new_line) if anchor_ok else None
        fixed = f.model_copy(
            update={
                "new_line": f.new_line if anchor_ok else None,
                "old_line": pd.old_for_new(f.new_line) if anchor_ok else None,
            }
        )
        fixed.fingerprint = compute_fingerprint(fixed, line_text)
        result.valid.append(fixed)
        if anchor_ok:
            result.anchored.append(fixed)
    return result
