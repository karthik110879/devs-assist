import shutil
from pathlib import Path

from app.engine.filter.walk import walk_repo
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.resolve.resolver import resolve_repo

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ingest_repo"
REPO_ID = "repo-1"


def test_ingest_fixture_proves_calls_edge_and_skipped_node_modules(tmp_path: Path) -> None:
    dest = tmp_path / "ingest_repo"
    shutil.copytree(FIXTURE, dest)

    walked = walk_repo(dest, max_bytes=1_048_576)
    records = {record.path: record for record in walked.files}

    assert records["node_modules"].skip_reason == "ignored_dir"
    assert "node_modules/pkg/index.js" not in walked.kept_paths
    assert set(walked.kept_paths) == {"app.py", "util.py"}

    parsed = ParseResult(
        files=[
            parse_file(
                REPO_ID,
                record.path,
                (dest / record.path).read_text(encoding="utf-8"),
                record.language or "",
            )
            for record in walked.files
            if not record.skipped
        ]
    )
    resolved = resolve_repo(parsed)
    calls = [edge for edge in resolved.edges if edge.kind == "CALLS"]
    to_helper = [edge for edge in calls if edge.to_id == f"{REPO_ID}:util.py::helper"]

    assert len(to_helper) == 1
    assert to_helper[0].from_id == f"{REPO_ID}:app.py::run"
    assert to_helper[0].resolution == "exact"
    assert not any(edge.line == 7 for edge in calls)
