import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from pathspec import GitIgnoreSpec

IGNORE_DIR_NAMES = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
        "coverage",
        "__pycache__",
        ".next",
        "target",
        "vendor",
        "tmp",
        "log",
        "storage",
        ".bundle",
        ".angular",
        ".cache",
        "storybook-static",
        ".turbo",
        "out",
    }
)
GENERATED_DIR_PATHS = frozenset(
    {
        "public/assets",
        "public/packs",
        "public/packs-test",
        "app/assets/builds",
    }
)
LOCKFILE_NAMES = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "Gemfile.lock",
        "poetry.lock",
        "Pipfile.lock",
        "Cargo.lock",
        "composer.lock",
        "go.sum",
    }
)
KNOWN_FILENAMES = {
    "Gemfile": "ruby",
    "Rakefile": "ruby",
    "config.ru": "ruby",
}
LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".rb": "ruby",
    ".rake": "ruby",
    ".ru": "ruby",
    ".erb": "ruby",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".html": "html",
    ".css": "css",
    ".scss": "scss",
}
BINARY_SAMPLE_BYTES = 8192


class FilterError(Exception):
    """Raised when a clone workspace cannot be walked."""


@dataclass(frozen=True)
class FileRecord:
    path: str
    language: str | None
    content_hash: str | None
    skipped: bool
    skip_reason: str | None


@dataclass(frozen=True)
class WalkResult:
    files: tuple[FileRecord, ...]
    kept_paths: tuple[str, ...]
    seen: int
    kept: int
    skipped: int

    @property
    def counts(self) -> dict[str, int]:
        return {"seen": self.seen, "kept": self.kept, "skipped": self.skipped}


def detect_language(path: str) -> str | None:
    name = Path(path).name
    if name in KNOWN_FILENAMES:
        return KNOWN_FILENAMES[name]
    suffix = Path(path).suffix.lower()
    return LANGUAGE_BY_SUFFIX.get(suffix)


def walk_repo(root: str | Path, max_bytes: int) -> WalkResult:
    workspace = Path(root)
    if not workspace.is_dir():
        raise FilterError("Clone workspace is missing")

    records: list[FileRecord] = []
    gitignores: list[tuple[Path, GitIgnoreSpec]] = []
    _load_gitignore(workspace, gitignores)

    for dirpath, dirnames, filenames in os.walk(workspace, topdown=True, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            child = current / name
            relative = child.relative_to(workspace).as_posix()
            reason = _directory_skip_reason(workspace, child, relative, name, gitignores)
            if reason is not None:
                records.append(_skipped(relative, reason))
                continue
            kept_dirs.append(name)
            _load_gitignore(child, gitignores)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            child = current / name
            relative = child.relative_to(workspace).as_posix()
            records.append(
                _classify_file(workspace, child, relative, max_bytes, gitignores)
            )

    files = tuple(records)
    kept_paths = tuple(record.path for record in files if not record.skipped)
    skipped = sum(1 for record in files if record.skipped)
    kept = len(kept_paths)
    return WalkResult(
        files=files,
        kept_paths=kept_paths,
        seen=kept + skipped,
        kept=kept,
        skipped=skipped,
    )


def _classify_file(
    root: Path,
    path: Path,
    relative: str,
    max_bytes: int,
    gitignores: list[tuple[Path, GitIgnoreSpec]],
) -> FileRecord:
    if path.is_symlink() or not _inside_workspace(root, path):
        return _skipped(relative, "symlink")
    if _gitignore_match(path, gitignores, is_dir=False):
        return _skipped(relative, "gitignore")

    name = path.name
    if name.endswith(".min.js") or name.endswith(".min.css"):
        return _skipped(relative, "minified")
    if name.endswith("_pb2.py") or name.endswith(".pyc"):
        return _skipped(relative, "generated")
    if name in LOCKFILE_NAMES:
        return _skipped(relative, "lockfile")

    try:
        size = path.stat().st_size
    except OSError:
        return _skipped(relative, "unreadable")
    if size > max_bytes:
        return _skipped(relative, "too_large")

    language = detect_language(relative)
    if language is None:
        return _skipped(relative, "unsupported_language")

    try:
        data = path.read_bytes()
    except OSError:
        return _skipped(relative, "unreadable")
    if b"\0" in data[:BINARY_SAMPLE_BYTES]:
        return _skipped(relative, "binary")
    return FileRecord(
        path=relative,
        language=language,
        content_hash=hashlib.sha256(data).hexdigest(),
        skipped=False,
        skip_reason=None,
    )


def _directory_skip_reason(
    root: Path,
    path: Path,
    relative: str,
    name: str,
    gitignores: list[tuple[Path, GitIgnoreSpec]],
) -> str | None:
    if path.is_symlink() or not _inside_workspace(root, path):
        return "symlink"
    if name in IGNORE_DIR_NAMES:
        return "ignored_dir"
    if relative in GENERATED_DIR_PATHS:
        return "generated"
    if _gitignore_match(path, gitignores, is_dir=True):
        return "gitignore"
    return None


def _load_gitignore(directory: Path, gitignores: list[tuple[Path, GitIgnoreSpec]]) -> None:
    gitignore = directory / ".gitignore"
    if not gitignore.is_file() or gitignore.is_symlink():
        return
    try:
        lines = gitignore.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    gitignores.append((directory, GitIgnoreSpec.from_lines(lines)))


def _gitignore_match(
    path: Path,
    gitignores: list[tuple[Path, GitIgnoreSpec]],
    *,
    is_dir: bool,
) -> bool:
    for base, spec in gitignores:
        try:
            local = path.relative_to(base).as_posix()
        except ValueError:
            continue
        candidates = (local, f"{local}/") if is_dir else (local,)
        if any(spec.match_file(candidate) for candidate in candidates):
            return True
    return False


def _inside_workspace(root: Path, path: Path) -> bool:
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    return resolved_path == resolved_root or resolved_root in resolved_path.parents


def _skipped(path: str, reason: str) -> FileRecord:
    return FileRecord(
        path=path,
        language=None,
        content_hash=None,
        skipped=True,
        skip_reason=reason,
    )
