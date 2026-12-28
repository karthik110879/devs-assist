import shutil
from pathlib import Path

from app.engine.filter.walk import walk_repo

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "filter_repo"


def _copy_fixture(tmp_path: Path) -> Path:
    dest = tmp_path / "filter_repo"
    shutil.copytree(FIXTURE, dest)
    git_dir = dest / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]\n", encoding="utf-8")
    return dest


def _by_path(result):
    return {record.path: record for record in result.files}


def test_walk_keeps_rails_angular_and_react_source(tmp_path: Path) -> None:
    result = walk_repo(_copy_fixture(tmp_path), max_bytes=1_048_576)
    kept = set(result.kept_paths)

    assert "app/models/user.rb" in kept
    assert "app/views/users/show.html.erb" in kept
    assert "Gemfile" in kept
    assert "src/app/app.component.ts" in kept
    assert "src/app/app.component.html" in kept
    assert "src/app/app.component.scss" in kept
    assert "src/App.tsx" in kept
    assert "src/index.js" in kept
    assert result.seen == result.kept + result.skipped
    assert result.kept == len(kept)


def test_walk_skips_noise_and_unsupported_files(tmp_path: Path) -> None:
    result = walk_repo(_copy_fixture(tmp_path), max_bytes=1_048_576)
    records = _by_path(result)

    assert records["node_modules"].skip_reason == "ignored_dir"
    assert records[".git"].skip_reason == "ignored_dir"
    assert records["dist"].skip_reason == "ignored_dir"
    assert records["tmp"].skip_reason == "ignored_dir"
    assert records["log"].skip_reason == "ignored_dir"
    assert records["public/packs"].skip_reason == "generated"
    assert records["static/app.min.js"].skip_reason == "minified"
    assert records["Gemfile.lock"].skip_reason == "lockfile"
    assert records["secret.rb"].skip_reason == "gitignore"
    assert records["ignored_notes"].skip_reason == "gitignore"
    assert records["README.md"].skip_reason == "unsupported_language"
    assert "node_modules/pkg/index.js" not in records
    assert "tmp/cache/foo" not in records
    assert "public/packs/app.js" not in records


def test_walk_skips_binary_and_oversized_files(tmp_path: Path) -> None:
    (tmp_path / "app.rb").write_bytes(b"class App\nend\n")
    (tmp_path / "blob.rb").write_bytes(b"\0binary")
    (tmp_path / "huge.rb").write_bytes(b"a" * 32)

    result = walk_repo(tmp_path, max_bytes=16)
    records = _by_path(result)

    assert records["app.rb"].skipped is False
    assert records["app.rb"].content_hash
    assert records["blob.rb"].skip_reason == "binary"
    assert records["huge.rb"].skip_reason == "too_large"
