from pathlib import PurePosixPath

EXTENSIONS = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".cjs": "javascript", ".ts": "typescript", ".tsx": "typescript", ".java": "java",
    ".go": "go", ".rb": "ruby", ".rs": "rust", ".php": "php", ".cs": "csharp",
    ".kt": "kotlin", ".swift": "swift", ".c": "c", ".h": "c", ".cpp": "cpp",
    ".cc": "cpp", ".hpp": "cpp", ".sql": "sql", ".sh": "shell",
    ".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml",
    ".md": "markdown", ".html": "html", ".css": "css",
}
FILENAMES = {"Dockerfile": "dockerfile", "Makefile": "make"}

CONFIG_NAMES = {
    "pyproject.toml", "setup.cfg", "requirements.txt", "package.json", "tsconfig.json",
    "pom.xml", "build.gradle", "go.mod", "Dockerfile", "docker-compose.yml",
    "compose.yaml", ".env.example", "Makefile", "alembic.ini",
}


def detect_language(path: str) -> str:
    p = PurePosixPath(path)
    return FILENAMES.get(p.name) or EXTENSIONS.get(p.suffix.lower(), "unknown")


def is_config_file(path: str) -> bool:
    p = PurePosixPath(path)
    return p.name in CONFIG_NAMES or p.suffix.lower() in {".toml", ".ini", ".cfg"}


def is_test_file(path: str) -> bool:
    p = PurePosixPath(path)
    name = p.name.lower()
    parts = {x.lower() for x in p.parts[:-1]}
    return (
        name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.js", ".spec.ts", ".spec.js", "test.java"))
        or bool(parts & {"tests", "test", "__tests__", "spec"})
    )
