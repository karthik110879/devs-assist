from pathlib import PurePosixPath

SECRET_NAMES = frozenset({".env", "secrets.yml", "master.key"})
SECRET_SUFFIXES = (".pem", ".key")
CREDENTIALS_PREFIX = "credentials"


def is_secret_path(path: str, *, parsed_code: bool = False) -> bool:
    """True when a file's content must never be stored.

    Parsed code skips the `credentials*` rule, so files like `credentials_controller.rb`
    stay readable.
    """
    parts = PurePosixPath(path.lower()).parts
    name = parts[-1] if parts else ""
    if name == ".env.example":
        return False
    if name in SECRET_NAMES or name.startswith(".env.") or name.endswith(SECRET_SUFFIXES):
        return True
    return not parsed_code and any(part.startswith(CREDENTIALS_PREFIX) for part in parts)
