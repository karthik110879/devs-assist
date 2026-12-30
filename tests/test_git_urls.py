import pytest

from app.engine.git.urls import UnsafeGitUrl, validate_git_url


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
