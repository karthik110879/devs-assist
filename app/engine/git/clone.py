import logging
import os
import shutil
import stat
import subprocess
from pathlib import Path
from uuid import UUID

logger = logging.getLogger(__name__)


class CloneError(Exception):
    """Raised when a repository cannot be cloned into the workspace."""


def workspace_path(root: str | Path, job_id: UUID | str, repo_id: UUID | str) -> Path:
    return Path(root) / str(job_id) / str(repo_id)


def remove_workspace(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, onexc=_clear_readonly)


def remove_repo_workspaces(root: str | Path, repo_id: UUID | str) -> None:
    base = Path(root)
    if not base.is_dir():
        return
    repo_name = str(repo_id)
    for job_dir in base.iterdir():
        if not job_dir.is_dir():
            continue
        target = job_dir / repo_name
        if target.exists():
            remove_workspace(target)
        if job_dir.exists() and not any(job_dir.iterdir()):
            job_dir.rmdir()


def _clear_readonly(func: object, path: str, _exc: BaseException) -> None:
    os.chmod(path, stat.S_IWRITE)
    if callable(func):
        func(path)


def clone_repo(
    git_url: str,
    dest: Path,
    branch: str | None,
    timeout_seconds: float,
    max_bytes: int,
) -> str:
    if dest.exists():
        remove_workspace(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    command = ["clone", "--depth", "1"]
    if branch:
        command.extend(["--branch", branch])
    command.extend(["--", git_url, str(dest)])

    try:
        _run_git(command, timeout_seconds)
        sha = _run_git(["-C", str(dest), "rev-parse", "HEAD"], timeout_seconds)
        size = _workspace_size(dest)
        if size > max_bytes:
            raise CloneError("Clone exceeded size cap")
        return sha
    except Exception:
        remove_workspace(dest)
        raise


def _run_git(args: list[str], timeout_seconds: float) -> str:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    try:
        completed = subprocess.run(
            ["git", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise CloneError("Clone timed out") from exc
    except FileNotFoundError as exc:
        raise CloneError("git is not available") from exc

    if completed.returncode != 0:
        logger.warning("git command failed with exit code %s", completed.returncode)
        raise CloneError("Clone failed")
    return completed.stdout.strip()


def _workspace_size(path: Path) -> int:
    total = 0
    for file_path in path.rglob("*"):
        if file_path.is_file():
            total += file_path.stat().st_size
    return total
