import ipaddress
from urllib.parse import urlparse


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
