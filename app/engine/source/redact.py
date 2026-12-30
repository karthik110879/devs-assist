"""Mask secret values in stored config files without changing line numbers.

Rules err toward masking. A value is kept only when it is empty, a boolean or null, or a pure
reference to a variable. In JSON and TOML manifests, version numbers are kept too, so a
dependency such as `jsonwebtoken` still shows its version.
"""

import re
from collections.abc import Callable

MASK = "***"
SENSITIVE_WORDS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "apikey",
    "accesskey",
    "privatekey",
    "credential",
    "authkey",
)
CLOSERS = "\"',;)}]"
LITERALS = frozenset({"", "true", "false", "yes", "no", "on", "off", "null", "~"})

_REFERENCE = re.compile(
    r"\$\{\w+\}"
    r"|\$[A-Z_][A-Z0-9_]*"
    r"|<%=\s*ENV(?:\[\s*[\"']\w+[\"']\s*\]|\.fetch\(\s*[\"']\w+[\"']\s*\))\s*-?%>"
)
_VERSION = re.compile(r"[\^~<>=!]*\s*\d+(?:\.(?:\d+|[x*]))+(?:[-+.][\w.]+)?")
_QUOTED = re.compile(r"(\"(?:\\.|[^\"\\])*\"|'(?:''|[^'])*')\s*(?:#.*)?$")

# Templated parts may contain characters that would otherwise end a URL's user info.
_URL_PART = r"<%[^%\n]*%>|\$\{[^}\n]*\}|<(?!%)|\$(?!\{)"
_URL_LOGIN = re.compile(
    r"(?<![\w+.-])([A-Za-z][A-Za-z0-9+.-]*)://"
    rf"((?:{_URL_PART}|[^\s:/?#@\"'<$])*)"
    rf"(?::((?:{_URL_PART}|[^\s/\"'<$])*))?@"
)
_ASSIGNMENT = re.compile(
    r"(?<![\w.-])([\w.-]+)(\s*=(?!=)\s*)"
    r"(<%[^%\n]*%>|\"(?:\\.|[^\"\\\n])*\"|'[^'\n]*'|(?:\\.|[^\s\\])+)"
)
_INLINE_PAIR = re.compile(
    r"([{,]\s*)(\"[^\"]*\"|'[^']*'|[^\s{}\[\],:\"']+)(\s*:\s*)"
    r"(\$\{[^}]*\}|<%[^%]*%>|\"(?:\\.|[^\"\\])*\"|'[^']*'|[\[{].*|[^,}\]]+)"
)
_JSON_TOKEN = re.compile(
    r"\"(?:\\.|[^\"\\\n])*\"|//[^\n]*|/\*.*?\*/|[{}\[\],:]|[^\s{}\[\],:\"/]+", re.DOTALL
)
_YAML_PREFIX = re.compile(r"\s*(?:-\s+)*")
_YAML_KEY = re.compile(r"(\"[^\"]*\"|'[^']*'|[^\s\"'{\[].*?):(?=\s|$)")
_YAML_NESTED = re.compile(r"(?:[&!]\S*(?:\s+|$))*(?:#.*)?$")
_YAML_BLOCK_SCALAR = re.compile(r"(?:[&!]\S*\s+)*[|>][-+\d]*\s*(?:#.*)?$")
_TOML_HEADER = re.compile(r"\s*\[\[?([^\]=]+)\]\]?\s*(?:#.*)?$")
_TOML_PAIR = re.compile(
    r"\s*(?:#\s*)?((?:\"[^\"]*\"|'[^']*'|[\w-]+)(?:\s*\.\s*(?:\"[^\"]*\"|'[^']*'|[\w-]+))*)"
    r"\s*=(?!=)\s*(.*)$"
)
_DOTENV_PAIR = re.compile(r"\s*(?:#\s*)?(?:export\s+)?([\w.-]+)\s*=\s*(.*)$")
_DOCKER_ENV = re.compile(r"\s*ENV\s+([\w.-]+)\s+(?!=)(.*)$", re.IGNORECASE)


def mask_config_secrets(text: str, language: str) -> str:
    masker = _MASKERS.get(language)
    masked = text if masker is None else masker(text)
    return _URL_LOGIN.sub(_mask_login, masked)


def _is_sensitive(key: str) -> bool:
    normalized = re.sub(r"[\s_.-]", "", key).lower()
    return any(word in normalized for word in SENSITIVE_WORDS)


def _is_kept(value: str, *, versions: bool = False) -> bool:
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        value = value[1:-1]
    value = value.strip()
    if value.lower() in LITERALS or _REFERENCE.fullmatch(value):
        return True
    return versions and _VERSION.fullmatch(value) is not None


def _mask_value(value: str, *, versions: bool = False) -> str:
    """Mask a whole value, keeping its quotes and trailing comma. Trailing comments go too."""
    body = value.rstrip()
    comma = "," if body.endswith(",") else ""
    body = body.removesuffix(",")
    quoted = _QUOTED.match(body)
    if quoted is not None:
        core = quoted.group(1)
    elif body.startswith("# "):
        core = ""  # an empty value followed by a comment
    else:
        core = re.split(r"\s#", body, maxsplit=1)[0].rstrip()
    if _is_kept(core, versions=versions):
        return value
    quote = body[0] if body[0] in "\"'" else ""
    return f"{quote}{MASK}{quote}{comma}"


def _mask_login(match: re.Match[str]) -> str:
    scheme, user, password = match.groups()
    # Tokens often sit in the user part of http URLs. Elsewhere it is a plain name like `git`.
    if scheme.lower() in {"http", "https"} and not _is_kept(user):
        user = MASK
    if password is None:
        return f"{scheme}://{user}@"
    if not _is_kept(password):
        password = MASK
    return f"{scheme}://{user}:{password}@"


def _mask_assignments(line: str) -> str:
    def replace(match: re.Match[str]) -> str:
        key, separator, value = match.groups()
        if not _is_sensitive(key):
            return match.group(0)
        if value[0] in "\"'":
            return f"{key}{separator}{_mask_value(value)}"
        core = value.rstrip(CLOSERS)
        reference = _REFERENCE.match(value)
        if _is_kept(core) or (reference and not value[reference.end() :].strip(CLOSERS)):
            return match.group(0)
        return f"{key}{separator}{MASK}{value[len(core):]}"

    return _ASSIGNMENT.sub(replace, line)


def _mask_inline_pairs(line: str) -> str:
    def replace(match: re.Match[str]) -> str:
        start, key, separator, value = match.groups()
        if not _is_sensitive(key):
            return match.group(0)
        return f"{start}{key}{separator}{_mask_value(value)}"

    return _INLINE_PAIR.sub(replace, line)


def _mask_json(text: str) -> str:
    """Mask string and number values under sensitive keys, at any depth. Accepts comments."""
    out: list[str] = []
    position = 0
    stack: list[tuple[bool, bool]] = []  # (is_object, is_sensitive)
    key = ""
    is_value = False
    for match in _JSON_TOKEN.finditer(text):
        token = match.group(0)
        in_object, sensitive = stack[-1] if stack else (False, False)
        replacement = token
        if token.startswith(("//", "/*")):
            pass
        elif token in "{[":
            stack.append((token == "{", sensitive or (is_value and _is_sensitive(key))))
            is_value = False
        elif token in "}]":
            if stack:
                stack.pop()
            is_value = False
        elif token == ",":
            is_value = False
        elif token == ":":
            is_value = True
        elif in_object and not is_value:
            key = token
        elif sensitive or (in_object and _is_sensitive(key)):
            replacement = token if _is_kept(token, versions=True) else f'"{MASK}"'
        else:
            replacement = _mask_assignments(token)
        out.append(text[position : match.start()])
        out.append(replacement)
        position = match.end()
    out.append(text[position:])
    return "".join(out)


def _mask_yaml(text: str) -> str:
    out: list[str] = []
    parent: int | None = None  # column of a sensitive key whose values are nested below it
    block: int | None = None  # column of a sensitive key whose value continues below it
    for line in text.split("\n"):
        content = line.strip()
        indent = len(line) - len(line.lstrip())
        if not content:
            out.append(line)
            continue
        if block is not None and indent > block:
            out.append(f"{line[:indent]}{MASK}")
            continue

        prefix_end = _yaml_prefix_end(line, indent)
        pair = _YAML_KEY.match(line, prefix_end)
        if content.startswith("#"):
            # Comments may sit at any indent, so they never end a nested block.
            if parent is not None and indent > parent:
                out.append(f"{line[:indent]}# {MASK}")
            elif pair is not None and _is_sensitive(pair.group(1)):
                out.append(_mask_after(line, pair.end()))
            else:
                out.append(_mask_inline_pairs(_mask_assignments(line)))
            continue

        block = None
        is_item = re.match(r"-(?:\s|$)", content) is not None
        if parent is not None and not (indent > parent or (indent == parent and is_item)):
            parent = None

        if pair is None:
            if parent is None:
                out.append(_mask_inline_pairs(_mask_assignments(line)))
            else:
                out.append(_mask_after(line, prefix_end))
            continue

        value = line[pair.end() :].strip()
        if parent is None and not _is_sensitive(pair.group(1)):
            out.append(_mask_inline_pairs(_mask_assignments(line)))
        elif _YAML_NESTED.match(value):
            out.append(line)
            if parent is None:
                parent = prefix_end
        else:
            block = prefix_end
            is_block_scalar = _YAML_BLOCK_SCALAR.match(value) is not None
            out.append(line if is_block_scalar else _mask_after(line, pair.end()))
    return "\n".join(out)


def _yaml_prefix_end(line: str, indent: int) -> int:
    """Return where the key or item starts, after indentation, `#`, and list dashes."""
    start = indent
    while start < len(line) and line[start] == "#":
        start += 1
    match = _YAML_PREFIX.match(line, start)
    return start if match is None else match.end()


def _mask_after(line: str, start: int) -> str:
    rest = line[start:]
    value = rest.lstrip()
    if not value or value == "-":
        return line
    return f"{line[:start]}{rest[: len(rest) - len(value)]}{_mask_value(value)}"


def _mask_toml(text: str) -> str:
    out: list[str] = []
    section = False
    closing: str | None = None  # end of a multi-line string being masked
    depth = 0  # open brackets of a multi-line array being masked
    for line in text.split("\n"):
        if closing is not None:
            ended = closing in line
            out.append(closing if ended else MASK)
            closing = None if ended else closing
            continue
        if depth > 0:
            depth += _bracket_depth(line)
            out.append(line if line.strip() in {"", "]", "],"} else MASK)
            continue
        header = _TOML_HEADER.match(line)
        if header is not None:
            section = _is_sensitive(header.group(1))
            out.append(line)
            continue
        pair = _TOML_PAIR.match(line)
        if pair is None or not (section or _is_sensitive(pair.group(1))):
            out.append(_mask_assignments(line))
            continue
        value = pair.group(2)
        quotes = value[:3]
        if quotes in {'"""', "'''"}:
            if quotes not in value[3:]:
                closing = quotes
                out.append(f"{line[: pair.start(2)]}{quotes}{MASK}")
            else:
                out.append(f"{line[: pair.start(2)]}{quotes}{MASK}{quotes}")
            continue
        if value.startswith("["):
            depth = max(_bracket_depth(value), 0)
        out.append(line[: pair.start(2)] + (_mask_value(value, versions=True) if value else ""))
    return "\n".join(out)


def _bracket_depth(line: str) -> int:
    bare = re.sub(r"\"(?:\\.|[^\"\\])*\"|'[^']*'|#.*", "", line)
    return bare.count("[") - bare.count("]")


def _mask_dotenv(text: str) -> str:
    out: list[str] = []
    closing: str | None = None  # quote that ends a multi-line value being masked
    for line in text.split("\n"):
        if closing is not None:
            ended = closing in line
            out.append(f"{MASK}{closing}" if ended else MASK)
            closing = None if ended else closing
            continue
        pair = _DOTENV_PAIR.match(line)
        if pair is None or not pair.group(2) or not _is_sensitive(pair.group(1)):
            out.append(line)
            continue
        value = pair.group(2)
        if value[0] in "\"'" and value[0] not in value[1:]:
            closing = value[0]
            out.append(f"{line[: pair.start(2)]}{closing}{MASK}")
            continue
        out.append(line[: pair.start(2)] + _mask_value(value))
    return "\n".join(out)


def _mask_dockerfile(text: str) -> str:
    out: list[str] = []
    for line in text.split("\n"):
        pair = _DOCKER_ENV.match(line)
        if pair is not None and pair.group(2) and _is_sensitive(pair.group(1)):
            out.append(line[: pair.start(2)] + _mask_value(pair.group(2)))
        else:
            out.append(_mask_assignments(line))
    return "\n".join(out)


_MASKERS: dict[str, Callable[[str], str]] = {
    "json": _mask_json,
    "yaml": _mask_yaml,
    "toml": _mask_toml,
    "dotenv": _mask_dotenv,
    "dockerfile": _mask_dockerfile,
}
