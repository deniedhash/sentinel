from collections.abc import Iterable

from app.domain.enums import SEVERITY_RANK
from app.domain.models import ReviewFinding


def deduplicate(
    findings: list[ReviewFinding], already_published: Iterable[str] = ()
) -> list[ReviewFinding]:
    """Drop duplicates within a run (keeping the highest severity/confidence)
    and findings whose fingerprint was already published on this change request."""
    skip = set(already_published)
    best: dict[str, ReviewFinding] = {}
    for f in findings:
        if f.fingerprint in skip:
            continue
        cur = best.get(f.fingerprint)
        if cur is None or (SEVERITY_RANK[f.severity], f.confidence) > (
            SEVERITY_RANK[cur.severity],
            cur.confidence,
        ):
            best[f.fingerprint] = f
    return sorted(best.values(), key=lambda f: (-SEVERITY_RANK[f.severity], -f.confidence, f.file_path))
