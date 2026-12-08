import re
from dataclasses import dataclass, field

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class DiffLine:
    kind: str  # "add" | "del" | "ctx"
    old_line: int | None
    new_line: int | None
    text: str


@dataclass
class ParsedDiff:
    lines: list[DiffLine] = field(default_factory=list)

    @property
    def added_lines(self) -> set[int]:
        return {l.new_line for l in self.lines if l.kind == "add" and l.new_line}

    @property
    def deleted_lines(self) -> set[int]:
        return {l.old_line for l in self.lines if l.kind == "del" and l.old_line}

    @property
    def context_new_lines(self) -> set[int]:
        return {l.new_line for l in self.lines if l.kind == "ctx" and l.new_line}

    @property
    def commentable_new_lines(self) -> set[int]:
        """Lines on the new side visible in the diff (added or context)."""
        return self.added_lines | self.context_new_lines

    def line_text(self, new_line: int) -> str | None:
        for l in self.lines:
            if l.new_line == new_line:
                return l.text
        return None

    def old_for_new(self, new_line: int) -> int | None:
        for l in self.lines:
            if l.new_line == new_line:
                return l.old_line
        return None


def parse_diff(diff: str) -> ParsedDiff:
    """Parse unified-diff hunks (file headers tolerated and skipped)."""
    parsed = ParsedDiff()
    old_no = new_no = 0
    in_hunk = False
    for raw in diff.splitlines():
        m = HUNK_RE.match(raw)
        if m:
            old_no, new_no = int(m.group(1)), int(m.group(3))
            in_hunk = True
            continue
        if not in_hunk:
            continue  # ---/+++/diff --git headers
        if raw.startswith("\\"):  # "\ No newline at end of file"
            continue
        if raw.startswith("+"):
            parsed.lines.append(DiffLine("add", None, new_no, raw[1:]))
            new_no += 1
        elif raw.startswith("-"):
            parsed.lines.append(DiffLine("del", old_no, None, raw[1:]))
            old_no += 1
        else:
            parsed.lines.append(DiffLine("ctx", old_no, new_no, raw[1:] if raw.startswith(" ") else raw))
            old_no += 1
            new_no += 1
    return parsed


def is_formatting_only(diff: str) -> bool:
    """True when added and removed lines are identical after stripping all
    whitespace (indentation / spacing / blank-line changes)."""
    parsed = parse_diff(diff)

    def norm(kind: str) -> list[str]:
        return sorted("".join(l.text.split()) for l in parsed.lines if l.kind == kind and l.text.strip())

    return bool(parsed.lines) and norm("add") == norm("del")
