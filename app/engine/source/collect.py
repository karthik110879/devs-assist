from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

from app.engine.filter.secrets import is_secret_path
from app.engine.filter.walk import BINARY_SAMPLE_BYTES
from app.engine.parse.model import ParseResult
from app.engine.source.redact import mask_config_secrets
from app.engine.store.sources import SourceFile

README_LANGUAGES = {
    "": "text",
    ".txt": "text",
    ".md": "markdown",
    ".markdown": "markdown",
    ".mdx": "markdown",
    ".rst": "rst",
    ".rdoc": "rdoc",
    ".adoc": "asciidoc",
}
CONFIG_PATTERNS = (
    ("package.json", "json"),
    ("tsconfig*.json", "json"),
    ("angular.json", "json"),
    ("pyproject.toml", "toml"),
    ("requirements*.txt", "text"),
    (".env.example", "dotenv"),
    ("dockerfile", "dockerfile"),
)
CODE_SUFFIXES = frozenset({".sql", ".jbuilder", ".haml", ".slim"})
YAML_SUFFIXES = frozenset({".yml", ".yaml"})


@dataclass(frozen=True)
class SourceSnapshot:
    files: tuple[SourceFile, ...]
    supplementary_stored: int
    supplementary_skipped: int

    @property
    def counts(self) -> dict[str, int]:
        return {
            "sources_stored": len(self.files),
            "supplementary_stored": self.supplementary_stored,
            "supplementary_skipped": self.supplementary_skipped,
        }


def classify_supplementary(path: str) -> tuple[str, str] | None:
    """Return (kind, language) for files worth storing that the parser does not read."""
    lowered = PurePosixPath(path.lower())
    name, suffix, directories = lowered.name, lowered.suffix, lowered.parts[:-1]
    if lowered.stem == "readme" and suffix in README_LANGUAGES:
        return "doc", README_LANGUAGES[suffix]
    if suffix == ".md" and "docs" in directories:
        return "doc", "markdown"
    for pattern, language in CONFIG_PATTERNS:
        if fnmatchcase(name, pattern):
            return "config", language
    if suffix in YAML_SUFFIXES and "config" in directories:
        return "config", "yaml"
    if suffix in CODE_SUFFIXES:
        return "code", suffix[1:]
    return None


def count_lines(text: str) -> int:
    """Count lines on newlines only, as Tree-sitter and the chunker do."""
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def collect_sources(
    workspace: str | Path,
    parsed: ParseResult,
    repo_files: Iterable[dict[str, Any]],
    *,
    max_file_bytes: int,
    max_total_bytes: int,
) -> SourceSnapshot:
    code = _parsed_sources(parsed)
    supplementary, skipped = _supplementary_sources(
        Path(workspace), repo_files, max_file_bytes, max_total_bytes
    )
    return SourceSnapshot(
        files=(*code, *supplementary),
        supplementary_stored=len(supplementary),
        supplementary_skipped=skipped,
    )


def _parsed_sources(parsed: ParseResult) -> list[SourceFile]:
    files: list[SourceFile] = []
    for item in parsed.files:
        if item.skipped or is_secret_path(item.path, parsed_code=True):
            continue
        symbol = next((symbol for symbol in item.symbols if symbol.kind == "File"), None)
        if symbol is not None:
            files.append(_source_file(item.path, "code", item.language or "text", symbol.source))
    return files


def _supplementary_sources(
    workspace: Path,
    repo_files: Iterable[dict[str, Any]],
    max_file_bytes: int,
    max_total_bytes: int,
) -> tuple[list[SourceFile], int]:
    paths = [
        str(row["path"]) for row in repo_files if row["skip_reason"] == "unsupported_language"
    ]
    files: list[SourceFile] = []
    skipped = 0
    remaining = max_total_bytes
    # Shallow files first, so root manifests and READMEs win when the total cap is reached.
    for path in sorted(paths, key=lambda item: (item.count("/"), item)):
        classified = classify_supplementary(path)
        if classified is None:
            continue
        if is_secret_path(path):
            skipped += 1
            continue
        loaded = _read_text(workspace / path, min(max_file_bytes, remaining))
        if loaded is None:
            skipped += 1
            continue
        text, size = loaded
        remaining -= size
        kind, language = classified
        if kind == "config" and not _is_translation(path):
            text = mask_config_secrets(text, language)
        files.append(_source_file(path, kind, language, text))
    return files, skipped


def _read_text(path: Path, max_bytes: int) -> tuple[str, int] | None:
    try:
        if path.stat().st_size > max_bytes:
            return None
        data = path.read_bytes()
        if b"\0" in data[:BINARY_SAMPLE_BYTES]:
            return None
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n"), len(data)


def _is_translation(path: str) -> bool:
    # Translation keys such as `no_token` hold user-facing messages.
    return "/config/locales/" in f"/{path.lower()}"


def _source_file(path: str, kind: str, language: str, text: str) -> SourceFile:
    content = text.replace("\0", "")  # Postgres text rejects NUL
    return SourceFile(
        path=path,
        kind=kind,
        language=language,
        line_count=count_lines(content),
        content=content,
    )
