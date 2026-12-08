"""Tree-sitter based symbol/import extraction with a regex fallback."""
import re
from dataclasses import dataclass
from functools import lru_cache

from tree_sitter import Language, Parser


@dataclass(frozen=True)
class Symbol:
    name: str
    kind: str  # function | class | method | interface | type
    line: int  # 1-based


def _load(lang: str) -> Language | None:
    try:
        if lang == "python":
            import tree_sitter_python as m
            return Language(m.language())
        if lang == "javascript":
            import tree_sitter_javascript as m
            return Language(m.language())
        if lang == "typescript":
            import tree_sitter_typescript as m
            return Language(m.language_typescript())
        if lang == "java":
            import tree_sitter_java as m
            return Language(m.language())
        if lang == "go":
            import tree_sitter_go as m
            return Language(m.language())
    except Exception:
        return None
    return None


@lru_cache(maxsize=None)
def _parser(lang: str) -> Parser | None:
    language = _load(lang)
    return Parser(language) if language else None


# node type -> (kind, name-bearing field)
DEF_NODES = {
    "python": {"function_definition": "function", "class_definition": "class"},
    "javascript": {"function_declaration": "function", "class_declaration": "class", "method_definition": "method"},
    "typescript": {"function_declaration": "function", "class_declaration": "class",
                   "method_definition": "method", "interface_declaration": "interface",
                   "type_alias_declaration": "type"},
    "java": {"class_declaration": "class", "interface_declaration": "interface", "method_declaration": "method"},
    "go": {"function_declaration": "function", "method_declaration": "method", "type_spec": "type"},
}
IMPORT_NODES = {
    "python": {"import_statement", "import_from_statement"},
    "javascript": {"import_statement"},
    "typescript": {"import_statement"},
    "java": {"import_declaration"},
    "go": {"import_spec"},
}

REGEX_DEFS = [
    (re.compile(r"^\s*(?:async\s+)?(?:def|function|func)\s+(\w+)", re.M), "function"),
    (re.compile(r"^\s*(?:export\s+)?class\s+(\w+)", re.M), "class"),
]


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def extract_symbols(language: str, source: str) -> list[Symbol]:
    parser = _parser(language)
    if parser is None:
        return [
            Symbol(m.group(1), kind, source.count("\n", 0, m.start()) + 1)
            for rx, kind in REGEX_DEFS
            for m in rx.finditer(source)
        ]
    data = source.encode()
    tree = parser.parse(data)
    kinds = DEF_NODES.get(language, {})
    out: list[Symbol] = []
    for n in _walk(tree.root_node):
        kind = kinds.get(n.type)
        if not kind:
            continue
        name_node = n.child_by_field_name("name")
        if name_node is not None:
            out.append(Symbol(data[name_node.start_byte:name_node.end_byte].decode(), kind, n.start_point[0] + 1))
    return sorted(out, key=lambda s: s.line)


def extract_imports(language: str, source: str) -> list[str]:
    """Raw import statements, one per entry."""
    parser = _parser(language)
    if parser is None:
        return [l.strip() for l in source.splitlines() if re.match(r"\s*(import|from|require|use)\b", l)]
    data = source.encode()
    tree = parser.parse(data)
    wanted = IMPORT_NODES.get(language, set())
    return [
        data[n.start_byte:n.end_byte].decode().strip()
        for n in _walk(tree.root_node)
        if n.type in wanted
    ]


def enclosing_symbol(symbols: list[Symbol], line: int) -> Symbol | None:
    best = None
    for s in symbols:
        if s.line <= line:
            best = s
    return best


def python_module_candidates(import_stmt: str) -> list[str]:
    """Candidate repo paths for a python import statement."""
    m = re.match(r"\s*from\s+([\w.]+)\s+import", import_stmt)
    mods = [m.group(1)] if m else re.findall(r"import\s+([\w.]+)", import_stmt)
    paths: list[str] = []
    for mod in mods:
        base = mod.replace(".", "/")
        paths += [f"{base}.py", f"{base}/__init__.py"]
    return paths
