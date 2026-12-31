import posixpath
import re
import sys
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field

from app.engine.parse.model import RawImport

JS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
JS_ROOT_ALIASES = ("@/", "~/")
RUBY_LOAD_DIRS = ("lib", "spec", "test")
DEFAULT_EXPORT = "default"

_PYTHON_FROM = re.compile(r"from\s*([.\w]+)\s+import\b\s*(.+)", re.DOTALL)
_JS_SPECIFIER = re.compile(r"""(?:\bfrom|\brequire\s*\(|^import)\s*(['"])(.+?)\1""")
_JS_CLAUSE = re.compile(r"""import\s*(?:type\s+)?(.*?)\s*from\s*['"]""", re.DOTALL)
_JS_EXPORT = re.compile(r"""export\s*(?:type\s+)?(.*?)\s*from\s*['"]""", re.DOTALL)
_JS_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_RUBY_REQUIRE = re.compile(r"""(require_relative|require|load)[\s(]+(['"])([^'"]+)\2""")


@dataclass(frozen=True)
class ImportedName:
    """A local name bound by an import. `path` is None when the module is external."""

    local: str
    path: str | None
    symbol: str | None


@dataclass
class FileImport:
    """`targets` maps each imported module name to its in-repo path, or None if external."""

    targets: dict[str, str | None] = field(default_factory=dict)
    names: list[ImportedName] = field(default_factory=list)
    wildcard_paths: list[str] = field(default_factory=list)
    # Names this file passes on from another file, under the name it exports.
    exports: list[ImportedName] = field(default_factory=list)
    star_exports: list[str] = field(default_factory=list)


def read_import(item: RawImport, family: str, paths: Collection[str]) -> FileImport:
    if family == "python":
        return _read_python(item, paths)
    if family == "ruby":
        return _read_ruby(item, paths)
    return _read_js(item, paths)


def _read_python(item: RawImport, paths: Collection[str]) -> FileImport:
    text = re.sub(r"#[^\n]*", "", item.text).replace("\\\n", " ").strip()
    found = FileImport()
    from_import = _PYTHON_FROM.match(text)
    if from_import is None:
        for module, local in _aliases(text.removeprefix("import")):
            path = _python_path(module, item.file_path, paths)
            found.targets[module] = path
            found.names.append(ImportedName(local or module, path, None))
            package = module.split(".")[0]
            if local is None and package != module:
                package_path = _python_path(package, item.file_path, paths)
                found.names.append(ImportedName(package, package_path, None))
        return found

    module, clause = from_import.groups()
    module_path = _python_path(module, item.file_path, paths)
    prefix = module if module.endswith(".") else f"{module}."
    for name, local in _aliases(clause.strip().strip("()")):
        if name == "*":
            found.targets[module] = module_path
            if module_path is not None:
                found.wildcard_paths.append(module_path)
            continue
        submodule_path = _python_path(f"{prefix}{name}", item.file_path, paths)
        if submodule_path is not None:
            found.targets[f"{prefix}{name}"] = submodule_path
            found.names.append(ImportedName(local or name, submodule_path, None))
            continue
        # "." alone names nothing useful, so keep the imported name with it.
        module_name = module if module.strip(".") else f"{module}{name}"
        found.targets[module_name] = module_path
        found.names.append(ImportedName(local or name, module_path, name))
    return found


def _python_path(module: str, importer: str, paths: Collection[str]) -> str | None:
    folder = posixpath.dirname(importer)
    name = module.lstrip(".")
    level = len(module) - len(name)
    tail = name.replace(".", "/")
    if level:
        for _ in range(level - 1):
            if not folder:
                return None
            folder = posixpath.dirname(folder)
        return _python_file(posixpath.join(folder, tail), paths)

    if module in sys.stdlib_module_names:
        return None
    for root in _ancestors(folder):
        # A package folder is not an import root: `import neo4j` inside
        # `connectors/` means the library, even next to `connectors/neo4j.py`.
        if posixpath.join(root, "__init__.py") in paths:
            continue
        for base in (root, posixpath.join(root, "src")):
            path = _python_file(posixpath.join(base, tail), paths)
            if path is not None:
                return path
    return None


def _python_file(base: str, paths: Collection[str]) -> str | None:
    package = posixpath.join(base, "__init__.py")
    # `from . import x` names the folder itself, which has no `.py` form.
    if not base or base.endswith("/"):
        return _first_kept((package,), paths)
    return _first_kept((f"{base}.py", package), paths)


def _read_js(item: RawImport, paths: Collection[str]) -> FileImport:
    specifier = _JS_SPECIFIER.search(item.text)
    if specifier is None:
        return FileImport()
    module = specifier.group(2)
    path = _js_path(module, item.file_path, paths)
    found = FileImport(targets={module: path})

    export = _JS_EXPORT.match(item.text)
    if export is not None:
        _read_js_export(_JS_COMMENT.sub("", export.group(1)).strip(), path, found)
        return found
    clause_match = _JS_CLAUSE.match(item.text)
    if clause_match is None:
        return found
    clause = _JS_COMMENT.sub("", clause_match.group(1)).strip()
    namespace = re.search(r"\*\s*as\s+([\w$]+)", clause)
    if namespace is not None:
        found.names.append(ImportedName(namespace.group(1), path, None))
    default = re.match(r"[\w$]+", clause)
    if default is not None:
        found.names.append(ImportedName(default.group(), path, DEFAULT_EXPORT))
    named = re.search(r"\{(.*)\}", clause, re.DOTALL)
    if named is not None:
        for name, local in _aliases(_without_type(named.group(1))):
            found.names.append(ImportedName(local or name, path, name))
    return found


def _read_js_export(clause: str, path: str | None, found: FileImport) -> None:
    namespace = re.fullmatch(r"\*\s*as\s+([\w$]+)", clause)
    if namespace is not None:
        found.exports.append(ImportedName(namespace.group(1), path, None))
    elif clause == "*" and path is not None:
        found.star_exports.append(path)
    for name, exported in _aliases(_without_type(clause.strip("{} \n"))) if "{" in clause else []:
        found.exports.append(ImportedName(exported or name, path, name))


def _without_type(names: str) -> str:
    return re.sub(r"\btype\s+(?=[\w$])", "", names)


def _js_path(module: str, importer: str, paths: Collection[str]) -> str | None:
    if module.startswith(JS_ROOT_ALIASES):
        # The alias is set in build config. It almost always means the app root or its `src/`.
        for root in _ancestors(posixpath.dirname(importer)):
            for base in (posixpath.join(root, "src"), root, posixpath.join(root, "app")):
                path = _js_file(posixpath.join(base, module[2:]), paths)
                if path is not None:
                    return path
        return None
    if module.startswith("."):
        base = join_inside_repo(posixpath.dirname(importer), module)
    elif "/" in module and not module.startswith("@"):
        base = join_inside_repo("", module)
    else:
        return None
    return None if base is None else _js_file(base, paths)


def _js_file(base: str, paths: Collection[str]) -> str | None:
    candidates = [base]
    candidates.extend(f"{base}{extension}" for extension in JS_EXTENSIONS)
    candidates.extend(posixpath.join(base, f"index{extension}") for extension in JS_EXTENSIONS)
    stem, suffix = posixpath.splitext(base)
    if suffix in {".js", ".jsx", ".mjs", ".cjs"}:
        # TypeScript ESM code imports `./util.js` for a file named `util.ts`.
        candidates.extend((f"{stem}.ts", f"{stem}.tsx"))
    return _first_kept(candidates, paths)


def _read_ruby(item: RawImport, paths: Collection[str]) -> FileImport:
    match = _RUBY_REQUIRE.match(item.text)
    if match is None or "#{" in match.group(3):
        return FileImport()
    method, module = match.group(1), match.group(3)
    path = _ruby_path(method, module, item.file_path, paths)
    return FileImport(
        targets={module: path},
        wildcard_paths=[] if path is None else [path],
    )


def _ruby_path(method: str, module: str, importer: str, paths: Collection[str]) -> str | None:
    folder = posixpath.dirname(importer)
    if method == "require_relative":
        bases = [join_inside_repo(folder, module)]
    elif method == "load" or module.startswith("."):
        bases = [join_inside_repo("", module)]
    else:
        bases = [
            join_inside_repo(posixpath.join(root, load_dir), module)
            for root in _ancestors(folder)
            for load_dir in RUBY_LOAD_DIRS
        ]
    for base in bases:
        if base is None:
            continue
        path = _first_kept((f"{base}.rb", base), paths)
        if path is not None:
            return path
    return None


def _aliases(clause: str) -> list[tuple[str, str | None]]:
    """Split `a, b as c` into `(name, local alias)` pairs."""
    pairs: list[tuple[str, str | None]] = []
    for part in clause.split(","):
        words = part.split()
        if len(words) == 1:
            pairs.append((words[0], None))
        elif len(words) == 3 and words[1] == "as":
            pairs.append((words[0], words[2]))
    return pairs


def _ancestors(folder: str) -> list[str]:
    """The folder, then each parent, ending with the repo root as an empty string."""
    found = [folder]
    while folder:
        folder = posixpath.dirname(folder)
        found.append(folder)
    return found


def join_inside_repo(folder: str, relative: str) -> str | None:
    joined = posixpath.normpath(posixpath.join(folder, relative))
    if joined == ".":
        return ""
    if joined.startswith(("..", "/")):
        return None
    return joined


def _first_kept(candidates: Iterable[str], paths: Collection[str]) -> str | None:
    return next((path for path in candidates if path in paths), None)
