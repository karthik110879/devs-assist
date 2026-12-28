from pathlib import Path

from app.engine.parse.parser import parse_file

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "parse"
REPO_ID = "repo-1"


def _read(name: str) -> str:
    return (FIXTURE / name).read_text(encoding="utf-8")


def _symbols(parsed):
    return {symbol.qualified_name: symbol for symbol in parsed.symbols}


def test_parse_python_fixture_extracts_stable_symbols() -> None:
    parsed = parse_file(REPO_ID, "sample.py", _read("sample.py"), "python")
    symbols = _symbols(parsed)

    assert parsed.skipped is False
    assert "sample.py" in symbols
    assert symbols["sample.py"].kind == "File"
    assert symbols["sample.py::outer"].kind == "Function"
    assert symbols["sample.py::outer.inner"].kind == "Function"
    assert symbols["sample.py::User"].kind == "Class"
    assert symbols["sample.py::User.save"].kind == "Method"
    assert symbols["sample.py::User.save"].start_line > symbols["sample.py::User"].start_line
    assert any(item.name == "pkg" or (item.name and "pkg" in item.name) for item in parsed.imports)
    assert any(item.name == "helper" for item in parsed.calls)


def test_parse_ruby_fixture_extracts_stable_symbols() -> None:
    parsed = parse_file(REPO_ID, "sample.rb", _read("sample.rb"), "ruby")
    symbols = _symbols(parsed)

    assert "sample.rb::Admin" in symbols
    assert symbols["sample.rb::Admin"].kind == "Class"
    assert "sample.rb::Admin.User" in symbols
    assert symbols["sample.rb::Admin.User.save"].kind == "Method"
    assert any(item.name == "require" for item in parsed.imports)
    assert any(item.name == "helper" for item in parsed.calls)


def test_parse_typescript_fixture_extracts_stable_symbols() -> None:
    parsed = parse_file(REPO_ID, "sample.ts", _read("sample.ts"), "typescript")
    symbols = _symbols(parsed)

    assert symbols["sample.ts::User"].kind == "Class"
    assert symbols["sample.ts::User.save"].kind == "Method"
    assert symbols["sample.ts::run"].kind == "Function"
    assert parsed.imports
    assert any(item.name == "helper" for item in parsed.calls)


def test_parse_html_extracts_file_and_embedded_script() -> None:
    parsed = parse_file(REPO_ID, "page.html", _read("page.html"), "html")
    symbols = _symbols(parsed)

    assert symbols["page.html"].kind == "File"
    assert symbols["page.html::boot"].kind == "Function"
    assert any(item.name == "start" for item in parsed.calls)


def test_parse_erb_extracts_file_and_embedded_ruby() -> None:
    parsed = parse_file(REPO_ID, "show.html.erb", _read("show.html.erb"), "ruby")
    symbols = _symbols(parsed)

    assert symbols["show.html.erb"].kind == "File"
    assert symbols["show.html.erb::greet"].kind == "Function"
    assert any(item.name == "helper" for item in parsed.calls)


def test_parse_scss_keeps_file_symbol_only() -> None:
    parsed = parse_file(REPO_ID, "app.scss", _read("app.scss"), "scss")

    assert [symbol.kind for symbol in parsed.symbols] == ["File"]
    assert parsed.imports == []
    assert parsed.calls == []


def test_parse_keeps_file_when_tree_has_errors() -> None:
    parsed = parse_file(REPO_ID, "broken.py", _read("broken.py"), "python")

    assert parsed.skipped is False
    assert any(symbol.kind == "File" for symbol in parsed.symbols)
