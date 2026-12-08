"""Read-only investigation tools. The registry is the agent's ONLY capability:
no shell, no network (beyond the provider read API), no writes."""
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from app.domain.interfaces import SourceControlProvider
from app.domain.models import ChangedFile
from app.review import code_index
from app.review.language import detect_language, is_config_file, is_test_file

TOOL_NAMES = (
    "get_changed_files",
    "read_file_at_commit",
    "inspect_diff",
    "search_symbols",
    "find_references",
    "get_related_tests",
    "read_configuration",
)

MAX_TOOL_OUTPUT = 12_000
MAX_SCAN_FILES = 250
SOURCE_LANGS = {"python", "javascript", "typescript", "java", "go", "ruby", "rust", "php", "csharp", "kotlin"}


class ToolError(Exception):
    pass


def safe_path(path: str) -> str:
    p = path.strip().lstrip("/") if isinstance(path, str) else ""
    if not p or "\x00" in p or ".." in p.split("/") or path.startswith("/"):
        raise ToolError("invalid path")
    return p


def _spec(name: str, desc: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required, "additionalProperties": False},
        },
    }


S = {"type": "string"}
TOOL_SPECS = [
    _spec("get_changed_files", "List files changed by this change with language and size.", {}, []),
    _spec("read_file_at_commit", "Read a file at the head commit (optionally a line range).",
          {"path": S, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, ["path"]),
    _spec("inspect_diff", "Show the unified diff for one changed file with new-side line numbers.", {"path": S}, ["path"]),
    _spec("search_symbols", "Find definitions (functions/classes/types) by name substring across the repo.", {"query": S}, ["query"]),
    _spec("find_references", "Find usages of an identifier (word match) across source files.", {"symbol": S}, ["symbol"]),
    _spec("get_related_tests", "Find test files related to a source file or symbol.", {"path": S}, ["path"]),
    _spec("read_configuration", "Read a configuration file (pyproject, package.json, Dockerfile, ...). Omit path to list them.",
          {"path": S}, []),
]


def _clip(text: str, limit: int = MAX_TOOL_OUTPUT) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n...[truncated {len(text) - limit} chars]"


class AgentTools:
    def __init__(self, provider: SourceControlProvider, repo_id: str, head_sha: str,
                 files: list[ChangedFile], max_file_chars: int = 40_000):
        self._p, self._repo, self._sha = provider, repo_id, head_sha
        self._files = {f.path: f for f in files}
        self._max_file_chars = max_file_chars
        self._tree: list[str] | None = None
        self._cache: dict[str, str | None] = {}
        self._handlers: dict[str, Callable[..., Awaitable[str]]] = {
            "get_changed_files": self.get_changed_files,
            "read_file_at_commit": self.read_file_at_commit,
            "inspect_diff": self.inspect_diff,
            "search_symbols": self.search_symbols,
            "find_references": self.find_references,
            "get_related_tests": self.get_related_tests,
            "read_configuration": self.read_configuration,
        }
        assert set(self._handlers) == set(TOOL_NAMES)

    @property
    def specs(self) -> list[dict[str, Any]]:
        return TOOL_SPECS

    async def call(self, name: str, arguments: str | dict[str, Any]) -> str:
        handler = self._handlers.get(name)
        if handler is None:
            return f"ERROR: unknown tool {name!r}"
        try:
            args = json.loads(arguments) if isinstance(arguments, str) else arguments
            if not isinstance(args, dict):
                raise ToolError("arguments must be an object")
            return _clip(await handler(**args))
        except ToolError as e:
            return f"ERROR: {e}"
        except TypeError:
            return "ERROR: bad arguments"
        except json.JSONDecodeError:
            return "ERROR: arguments are not valid JSON"

    # -- helpers
    async def _tree_paths(self) -> list[str]:
        if self._tree is None:
            self._tree = await self._p.list_files(self._repo, self._sha)
        return self._tree

    async def _read(self, path: str) -> str | None:
        if path not in self._cache:
            self._cache[path] = await self._p.read_file(self._repo, path, self._sha)
        return self._cache[path]

    async def _source_paths(self) -> list[str]:
        paths = [p for p in await self._tree_paths() if detect_language(p) in SOURCE_LANGS]
        changed = [p for p in paths if p in self._files]
        others = [p for p in paths if p not in self._files]
        return (changed + others)[:MAX_SCAN_FILES]

    # -- tools
    async def get_changed_files(self) -> str:
        rows = [
            f"{f.path} [{detect_language(f.path)}] {'new ' if f.is_new else ''}{'deleted ' if f.is_deleted else ''}"
            f"{'renamed ' if f.is_renamed else ''}{'binary ' if f.is_binary else ''}diff={len(f.diff)}ch"
            for f in self._files.values()
        ]
        return "\n".join(rows) or "(no changed files)"

    async def read_file_at_commit(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        path = safe_path(path)
        content = await self._read(path)
        if content is None:
            raise ToolError("file not found at this commit")
        lines = content.splitlines()
        start = max(1, int(start_line))
        end = min(len(lines), int(end_line)) if end_line else len(lines)
        out = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))
        return _clip(out, self._max_file_chars)

    async def inspect_diff(self, path: str) -> str:
        path = safe_path(path)
        f = self._files.get(path)
        if f is None:
            raise ToolError("file is not part of the change")
        from app.review.diff_parser import parse_diff

        pd = parse_diff(f.diff)
        return "\n".join(
            f"{'+' if l.kind == 'add' else '-' if l.kind == 'del' else ' '} "
            f"new={l.new_line or '-'} old={l.old_line or '-'} | {l.text}"
            for l in pd.lines
        ) or "(empty or truncated diff)"

    async def search_symbols(self, query: str) -> str:
        q = str(query).lower().strip()
        if not q:
            raise ToolError("empty query")
        hits: list[str] = []
        for path in await self._source_paths():
            src = await self._read(path)
            if not src or q not in src.lower():
                continue
            for s in code_index.extract_symbols(detect_language(path), src):
                if q in s.name.lower():
                    hits.append(f"{path}:{s.line} {s.kind} {s.name}")
            if len(hits) >= 50:
                break
        return "\n".join(hits[:50]) or "no matches"

    async def find_references(self, symbol: str) -> str:
        sym = str(symbol).strip()
        if not re.fullmatch(r"[A-Za-z_][\w$]*", sym):
            raise ToolError("symbol must be an identifier")
        rx = re.compile(rf"\b{re.escape(sym)}\b")
        hits: list[str] = []
        for path in await self._source_paths():
            src = await self._read(path)
            if not src:
                continue
            for i, line in enumerate(src.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{path}:{i}: {line.strip()[:160]}")
                    if len(hits) >= 60:
                        return "\n".join(hits)
        return "\n".join(hits) or "no references"

    async def get_related_tests(self, path: str) -> str:
        path = safe_path(path)
        stem = re.sub(r"\.\w+$", "", path.rsplit("/", 1)[-1])
        tests = [p for p in await self._tree_paths() if is_test_file(p)]
        named = [p for p in tests if stem.lower() in p.lower()]
        found = named[:10]
        if len(found) < 5:
            for t in tests[:60]:
                if t in found:
                    continue
                src = await self._read(t)
                if src and re.search(rf"\b{re.escape(stem)}\b", src):
                    found.append(t)
                if len(found) >= 10:
                    break
        return "\n".join(found) or "no related tests found"

    async def read_configuration(self, path: str | None = None) -> str:
        configs = [p for p in await self._tree_paths() if is_config_file(p) and p.count("/") <= 2]
        if not path:
            return "\n".join(configs[:50]) or "no configuration files found"
        path = safe_path(path)
        if not is_config_file(path):
            raise ToolError("not a recognised configuration file")
        content = await self._read(path)
        if content is None:
            raise ToolError("file not found at this commit")
        return _clip(content, self._max_file_chars)
