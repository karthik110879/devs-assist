import subprocess
from pathlib import Path


def init_git_repo(path: Path, *, branch: str = "main", content: str = "hello\n") -> str:
    path.mkdir(parents=True, exist_ok=True)
    (path / "README.md").write_text(content, encoding="utf-8")
    _git(path, "init", "-b", branch)
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "Dev")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return _git(path, "rev-parse", "HEAD")


def add_branch_commit(path: Path, branch: str, content: str) -> str:
    _git(path, "checkout", "-b", branch)
    (path / "README.md").write_text(content, encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", f"add {branch}")
    return _git(path, "rev-parse", "HEAD")


def _git(path: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()
