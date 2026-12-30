from app.engine.chunk.chunker import chunk_repo
from app.engine.chunk.model import ChunkResult, CodeChunk
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file

REPO_ID = "repo-1"
MAX_CHARS = 800


def _parse(files: dict[str, tuple[str, str]]) -> ParseResult:
    return ParseResult(
        files=[
            parse_file(REPO_ID, path, source, language)
            for path, (source, language) in files.items()
        ]
    )


def _chunk(files: dict[str, tuple[str, str]], max_chars: int = MAX_CHARS) -> ChunkResult:
    return chunk_repo(_parse(files), max_chars)


def _owned(result: ChunkResult, symbol_id: str) -> list[CodeChunk]:
    return [chunk for chunk in result.chunks if chunk.symbol_id == symbol_id]


def test_every_function_has_chunks_covering_its_lines() -> None:
    files = {
        "sample.py": (
            "import os\n\n"
            "def outer():\n"
            "    def inner():\n"
            "        return 1\n"
            "    return inner()\n",
            "python",
        ),
        "sample.rb": ("def save\n  helper()\nend\n", "ruby"),
        "sample.tsx": (
            "export const Card = () => {\n  return helper();\n};\n",
            "tsx",
        ),
    }
    parsed = _parse(files)
    result = chunk_repo(parsed, MAX_CHARS)

    for item in parsed.files:
        for symbol in item.symbols:
            if symbol.kind not in {"Function", "Method"}:
                continue
            chunks = _owned(result, symbol.id)
            assert chunks, symbol.qualified_name
            assert all(chunk.repo_id == REPO_ID for chunk in chunks)
            assert all(chunk.file_path == item.path for chunk in chunks)
            covered = {
                line
                for chunk in chunks
                for line in range(chunk.start_line, chunk.end_line + 1)
            }
            assert set(range(symbol.start_line, symbol.end_line + 1)) <= covered


def test_split_chunks_stay_within_the_limit_and_rejoin() -> None:
    body = "\n".join(f"    value_{index} = {index}" for index in range(40))
    source = f"def big():\n{body}\n    return value_0\n"
    result = _chunk({"big.py": (source, "python")}, max_chars=120)
    chunks = [chunk for chunk in result.chunks if chunk.kind == "function"]

    assert len(chunks) > 1
    assert all(len(chunk.text) <= 120 for chunk in result.chunks)
    signature = "def big():"
    restored = chunks[0].text
    for chunk in chunks[1:]:
        assert chunk.text.startswith(signature + "\n")
        restored += "\n" + chunk.text.removeprefix(signature + "\n")
    assert restored == source.rstrip("\n") or restored == source


def test_a_line_longer_than_the_limit_is_split() -> None:
    source = "value = '" + ("x" * 200) + "'\n"
    result = _chunk({"long.py": (source, "python")}, max_chars=80)

    assert len(result.chunks) > 1
    assert all(len(chunk.text) <= 80 for chunk in result.chunks)
    assert "".join(chunk.text for chunk in result.chunks) == source
    assert len({chunk.id for chunk in result.chunks}) == len(result.chunks)


def test_ids_are_unique_and_stable() -> None:
    files = {
        "one.js": ("function a(){} function b(){}\n", "javascript"),
        "prop.py": (
            "class Item:\n"
            "    @property\n"
            "    def value(self):\n"
            "        return 1\n"
            "    @value.setter\n"
            "    def value(self, item):\n"
            "        self.item = item\n",
            "python",
        ),
    }
    first = _chunk(files)
    second = _chunk(files)

    assert [chunk.id for chunk in first.chunks] == [chunk.id for chunk in second.chunks]
    assert len({chunk.id for chunk in first.chunks}) == len(first.chunks)


def test_class_chunk_keeps_fields_and_skips_a_method_only_class() -> None:
    with_fields = _chunk(
        {
            "user.rb": (
                "class User\n  has_many :posts\n  def name\n    @name\n  end\nend\n",
                "ruby",
            )
        }
    )
    methods_only = _chunk(
        {"plain.py": ("class Plain:\n    def save(self):\n        return 1\n", "python")}
    )

    assert any(chunk.kind == "class" and "has_many" in chunk.text for chunk in with_fields.chunks)
    assert not any(chunk.kind == "class" for chunk in methods_only.chunks)


def test_last_method_line_is_not_copied_into_a_module_chunk() -> None:
    result = _chunk(
        {
            "a.py": ("class A:\n    def save(self):\n        return 1\n", "python"),
            "one.js": ("var x = 1; function a(){} function b(){}\n", "javascript"),
        }
    )

    assert [chunk.kind for chunk in result.chunks if chunk.file_path == "a.py"] == ["function"]
    # Code beside one-line functions is in no other chunk, so it must stay.
    assert any(
        chunk.kind == "module" and "var x" in chunk.text
        for chunk in result.chunks
        if chunk.file_path == "one.js"
    )


def test_css_file_yields_only_module_chunks() -> None:
    result = _chunk({"app.css": ("body {\n  color: red;\n}\n", "css")})

    assert result.chunks
    assert {chunk.kind for chunk in result.chunks} == {"module"}
    assert all(chunk.symbol_id == chunk.file_id for chunk in result.chunks)


def test_non_blank_lines_appear_in_some_chunk() -> None:
    source = "import os\n\ndef run():\n    return os.getcwd()\n"
    result = _chunk({"app.py": (source, "python")})
    covered = "\n".join(chunk.text for chunk in result.chunks)

    for line in source.split("\n"):
        if line.strip():
            assert line in covered
