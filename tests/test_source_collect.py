from pathlib import Path
from typing import Any

import pytest

from app.engine.filter.secrets import is_secret_path
from app.engine.filter.walk import walk_repo
from app.engine.parse.parser import parse_kept_files
from app.engine.source.collect import (
    SourceSnapshot,
    classify_supplementary,
    collect_sources,
    count_lines,
)
from app.engine.store.sources import SourceFile


def _write(root: Path, files: dict[str, str | bytes]) -> None:
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)


def _collect(root: Path, *, max_file: int = 100_000, max_total: int = 1_000_000) -> SourceSnapshot:
    rows: list[dict[str, Any]] = [
        {
            "path": record.path,
            "language": record.language,
            "skipped": record.skipped,
            "skip_reason": record.skip_reason,
        }
        for record in walk_repo(root, 1_000_000).files
    ]
    parsed = parse_kept_files("repo", root, rows)
    return collect_sources(
        root, parsed, rows, max_file_bytes=max_file, max_total_bytes=max_total
    )


def _by_path(snapshot: SourceSnapshot) -> dict[str, SourceFile]:
    return {item.path: item for item in snapshot.files}


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("README", ("doc", "text")),
        ("README.md", ("doc", "markdown")),
        ("packages/web/readme.rst", ("doc", "rst")),
        ("README.rdoc", ("doc", "rdoc")),
        ("docs/guide/setup.md", ("doc", "markdown")),
        ("package.json", ("config", "json")),
        ("apps/web/tsconfig.app.json", ("config", "json")),
        ("angular.json", ("config", "json")),
        ("pyproject.toml", ("config", "toml")),
        ("requirements-dev.txt", ("config", "text")),
        (".env.example", ("config", "dotenv")),
        ("Dockerfile", ("config", "dockerfile")),
        ("config/database.yml", ("config", "yaml")),
        ("api/config/environments/prod.yaml", ("config", "yaml")),
        ("db/structure.sql", ("code", "sql")),
        ("app/views/jobs/show.json.jbuilder", ("code", "jbuilder")),
        ("app/views/jobs/show.html.haml", ("code", "haml")),
        ("app/views/jobs/show.html.slim", ("code", "slim")),
        ("CHANGELOG.md", None),
        ("test/fixtures/users.yml", None),
        ("public/robots.txt", None),
        ("bin/rails", None),
    ],
)
def test_classifies_supplementary_files(path: str, expected: tuple[str, str] | None) -> None:
    assert classify_supplementary(path) == expected


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "api/.env.production",
        "certs/server.pem",
        "config/deploy.KEY",
        "config/secrets.yml",
        "config/master.key",
        "config/credentials.yml",
        "config/credentials/production.yml",
    ],
)
def test_secret_paths(path: str) -> None:
    assert is_secret_path(path)


def test_ordinary_paths_are_not_secret() -> None:
    assert not is_secret_path(".env.example")
    assert not is_secret_path("config/database.yml")
    assert not is_secret_path("app/credentials_controller.rb", parsed_code=True)
    assert is_secret_path(".env.rb", parsed_code=True)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("", 0), ("a", 1), ("a\n", 1), ("a\n\n", 2), ("a\nb", 2), ("a\fb\u2028c\n", 1)],
)
def test_counts_lines_on_newlines_only(text: str, expected: int) -> None:
    assert count_lines(text) == expected


def test_collects_code_docs_and_masked_config(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "app/main.py": "def run():\r\n    return 1\r\n",
            "app/credentials_controller.rb": "class CredentialsController\nend\n",
            "README.md": "# App\r\npassword: in docs\r\n",
            "config/database.yml": "user: app\npassword: hunter2\n",
            "config/locales/en.yml": "en:\n  no_token: Sign in first\n",
            "config/secrets.yml": "production: hunter2\n",
            "config/credentials/production.yml": "aws: hunter2\n",
            ".env": "API_KEY=hunter2\n",
            ".env.production": "API_KEY=hunter2\n",
            "certs/server.pem": "hunter2\n",
            "db/structure.sql": "CREATE TABLE users (password text);\n",
            "node_modules/pkg/package.json": "{}\n",
            ".gitignore": "docs/private/\n",
            "docs/private/notes.md": "private\n",
            "docs/setup.md": "setup\n",
        },
    )

    snapshot = _collect(tmp_path)
    files = _by_path(snapshot)

    assert set(files) == {
        "app/main.py",
        "app/credentials_controller.rb",
        "README.md",
        "config/database.yml",
        "config/locales/en.yml",
        "db/structure.sql",
        "docs/setup.md",
    }
    assert not any("hunter2" in item.content for item in snapshot.files)
    assert files["app/main.py"] == SourceFile(
        "app/main.py", "code", "python", 2, "def run():\n    return 1\n"
    )
    assert files["README.md"].content == "# App\npassword: in docs\n"
    assert files["config/database.yml"].content == "user: app\npassword: ***\n"
    assert files["config/locales/en.yml"].content == "en:\n  no_token: Sign in first\n"
    assert files["db/structure.sql"].kind == "code"
    # The two secret YAML files matched a supported pattern and were withheld.
    assert snapshot.counts == {
        "sources_stored": 7,
        "supplementary_stored": 5,
        "supplementary_skipped": 2,
    }


def test_skips_unreadable_text_and_strips_late_nul(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "README.md": b"a\0b\n",
            "docs/latin.md": b"caf\xe9\n",
            "docs/late.md": b"x" * 9000 + b"\0y\n",
            "app.py": b"a = 1\n" + b"#" * 9000 + b"\0\nb = 2\n",
        },
    )

    snapshot = _collect(tmp_path)
    files = _by_path(snapshot)

    assert set(files) == {"app.py", "docs/late.md"}
    assert snapshot.supplementary_skipped == 2
    assert files["docs/late.md"].content == "x" * 9000 + "y\n"
    assert "\0" not in files["app.py"].content
    assert files["app.py"].line_count == 3
    assert files["app.py"].content.split("\n")[2] == "b = 2"


def test_skips_symlinked_files(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, {"app.py": "a = 1\n"})
    outside = tmp_path / "outside.md"
    outside.write_text("outside\n", encoding="utf-8")
    try:
        (root / "README.md").symlink_to(outside)
    except OSError:
        pytest.skip("Symlinks are not available")

    assert set(_by_path(_collect(root))) == {"app.py"}


def test_caps_prefer_shallow_files_and_skip_whole_files(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "app.py": "a = 1\n" * 50,
            "docs/a.md": "a" * 60,
            "docs/b.md": "b" * 30,
            "docs/deep/c.md": "c" * 10,
            "package.json": "{}" + " " * 38,
            "README.md": "r" * 101,
        },
    )

    snapshot = _collect(tmp_path, max_file=100, max_total=80)

    # README exceeds the file cap. docs/a.md would exceed the total cap, but smaller files fit.
    assert [item.path for item in snapshot.files] == [
        "app.py",
        "package.json",
        "docs/b.md",
        "docs/deep/c.md",
    ]
    assert snapshot.supplementary_skipped == 2
