import pytest

from app.engine.git.urls import UnsafeGitUrl, source_url, validate_git_url


def test_validate_git_url_accepts_public_https() -> None:
    url = "https://github.com/org/backend.git"
    assert validate_git_url(url) == url


@pytest.mark.parametrize(
    "git_url",
    [
        "file:///tmp/repo.git",
        "http://github.com/org/backend.git",
        "ssh://git@github.com/org/backend.git",
        "git@github.com:org/backend.git",
        "https://localhost/org/backend.git",
        "https://app.localhost/org/backend.git",
        "https://127.0.0.1/org/backend.git",
        "https://[::1]/org/backend.git",
        "https://10.0.0.8/org/backend.git",
        "https://192.168.1.10/org/backend.git",
        "https://user:pass@github.com/org/backend.git",
        "https:///org/backend.git",
    ],
)
def test_validate_git_url_rejects_unsafe_urls(git_url: str) -> None:
    with pytest.raises(UnsafeGitUrl):
        validate_git_url(git_url)


@pytest.mark.parametrize(
    ("git_url", "path", "lines", "expected"),
    [
        (
            "https://github.com/org/app.git",
            "app/job.rb",
            (3, 9),
            "https://github.com/org/app/blob/abc/app/job.rb#L3-L9",
        ),
        (
            "https://www.GitHub.com/org/app/",
            "a.py",
            (3, 3),
            "https://github.com/org/app/blob/abc/a.py#L3",
        ),
        (
            "https://github.com/org/app",
            "docs/My #1 [x]?.MD",
            (1, 2),
            "https://github.com/org/app/blob/abc/docs/My%20%231%20%5Bx%5D%3F.MD?plain=1#L1-L2",
        ),
        (
            "https://gitlab.com/group/sub/app.git",
            "a.py",
            (3, 9),
            "https://gitlab.com/group/sub/app/-/blob/abc/a.py#L3-9",
        ),
        (
            "https://gitlab.com/org/app",
            "a.py",
            (3, 3),
            "https://gitlab.com/org/app/-/blob/abc/a.py#L3",
        ),
        (
            "https://bitbucket.org/org/app.git",
            "a.py",
            (3, 9),
            "https://bitbucket.org/org/app/src/abc/a.py#lines-3:9",
        ),
        (
            "https://bitbucket.org/org/app",
            "a.py",
            (3, 3),
            "https://bitbucket.org/org/app/src/abc/a.py#lines-3",
        ),
        ("https://git.example.com/org/app.git", "a.py", (3, 9), None),
        ("https://github.com.example.com/org/app.git", "a.py", (3, 9), None),
        ("https://github.com/", "a.py", (3, 9), None),
    ],
)
def test_source_url(git_url: str, path: str, lines: tuple[int, int], expected: str | None) -> None:
    assert source_url(git_url, "abc", path, *lines) == expected


def test_source_url_needs_a_commit() -> None:
    assert source_url("https://github.com/org/app", None, "a.py", 1, 2) is None
