import ipaddress
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urlparse

# GitHub shows these as formatted pages, where links to lines do nothing without `plain=1`.
_RENDERED_SUFFIXES = frozenset({".md", ".markdown", ".mdown", ".mkd", ".rst", ".adoc"})


class UnsafeGitUrl(ValueError):
    """Raised when a Git URL is not a public HTTPS URL."""


def validate_git_url(git_url: str) -> str:
    raw = git_url.strip()
    if not raw:
        raise UnsafeGitUrl("Git URL must be a public HTTPS URL")

    lowered = raw.lower()
    if lowered.startswith("git@") or lowered.startswith("ssh://"):
        raise UnsafeGitUrl("Git URL must be a public HTTPS URL")

    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https":
        raise UnsafeGitUrl("Git URL must be a public HTTPS URL")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeGitUrl("Git URL must not include credentials")

    host = parsed.hostname
    if not host:
        raise UnsafeGitUrl("Git URL must include a host")

    hostname = host.lower().rstrip(".")
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise UnsafeGitUrl("Git URL host is not allowed")

    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return raw

    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_reserved
        or address.is_multicast
    ):
        raise UnsafeGitUrl("Git URL host is not allowed")
    return raw


def source_url(
    git_url: str, commit_sha: str | None, path: str, start_line: int, end_line: int
) -> str | None:
    """Link to lines at one commit, or None for a host whose link format is not known."""
    parsed = urlparse(git_url)
    host = (parsed.hostname or "").lower().rstrip(".").removeprefix("www.")
    # A stored URL may already be encoded, so it is decoded first.
    repo = quote(unquote(parsed.path).strip("/").removesuffix(".git"))
    if not commit_sha or not repo:
        return None
    base, file = f"https://{host}/{repo}", f"{quote(commit_sha, safe='')}/{quote(path)}"
    several = end_line > start_line
    if host == "github.com":
        plain = "?plain=1" if PurePosixPath(path).suffix.lower() in _RENDERED_SUFFIXES else ""
        lines = f"L{start_line}-L{end_line}" if several else f"L{start_line}"
        return f"{base}/blob/{file}{plain}#{lines}"
    if host == "gitlab.com":
        lines = f"L{start_line}-{end_line}" if several else f"L{start_line}"
        return f"{base}/-/blob/{file}#{lines}"
    if host == "bitbucket.org":
        lines = f"{start_line}:{end_line}" if several else f"{start_line}"
        return f"{base}/src/{file}#lines-{lines}"
    return None
