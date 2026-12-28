import subprocess
from pathlib import Path

import pytest
from git_fixtures import add_branch_commit, init_git_repo

from app.engine.git.clone import CloneError, clone_repo, workspace_path


def test_workspace_path_uses_job_and_repo_ids(tmp_path: Path) -> None:
    path = workspace_path(tmp_path, "job-1", "repo-2")
    assert path == tmp_path / "job-1" / "repo-2"


def test_clone_repo_copies_default_branch_and_sha(tmp_path: Path) -> None:
    source = tmp_path / "source"
    sha = init_git_repo(source)
    dest = tmp_path / "workspace" / "repo"

    cloned_sha = clone_repo(str(source), dest, None, 30, 10_000_000)

    assert cloned_sha == sha
    assert (dest / "README.md").read_text(encoding="utf-8") == "hello\n"
    assert (dest / ".git").exists()


def test_clone_repo_checks_out_requested_branch(tmp_path: Path) -> None:
    source = tmp_path / "source"
    init_git_repo(source)
    feature_sha = add_branch_commit(source, "feature", "feature branch\n")
    dest = tmp_path / "clone"

    cloned_sha = clone_repo(str(source), dest, "feature", 30, 10_000_000)

    assert cloned_sha == feature_sha
    assert (dest / "README.md").read_text(encoding="utf-8") == "feature branch\n"


def test_clone_repo_fails_when_over_size_cap(tmp_path: Path) -> None:
    source = tmp_path / "source"
    init_git_repo(source, content="x" * 2048)
    dest = tmp_path / "clone"

    with pytest.raises(CloneError, match="size cap"):
        clone_repo(str(source), dest, None, 30, 10)

    assert not dest.exists()


def test_clone_repo_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dest = tmp_path / "clone"

    def _timeout(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd=["git", "clone"], timeout=0.01)

    monkeypatch.setattr("app.engine.git.clone.subprocess.run", _timeout)

    with pytest.raises(CloneError, match="timed out"):
        clone_repo("https://github.com/org/backend.git", dest, None, 0.01, 10_000_000)

    assert not dest.exists()
