import asyncio
from collections import Counter
from typing import Any, get_args

import pytest
from pydantic import ValidationError
from retrieval_world import World, fixture_files

from app.engine.embed.errors import EmbeddingError
from evals.dataset import Dataset, Kind, Question, load_datasets
from evals.metrics import Hit, Score, average, matches, score
from evals.run import MODES, EvalError, evaluate

COMMIT = "a" * 40
FACT = {"text": "It saves the job", "evidence": "app/models/job.rb:1-2"}


def _dataset(expected: list[str], evidence: str = FACT["evidence"]) -> Dataset:
    fact = {**FACT, "evidence": evidence}
    return Dataset(
        name="rails_app",
        repo={"git_url": "https://example.com/rails_app.git", "branch": "", "commit": COMMIT},
        questions=[
            {
                "id": "job-1",
                "kind": "locate",
                "question": "Where is the job model?",
                "expected": expected,
                "facts": [fact],
            },
            {
                "id": "job-2",
                "kind": "unanswerable",
                "question": "Which queue sends invoices?",
                "expected": [],
                "facts": [fact],
            },
        ],
    )


def _evaluate(dataset: Dataset, commit: str = COMMIT, repo: str = "rails_app") -> str:
    async def _run() -> str:
        world = World()
        pinned = await world.add(repo, fixture_files("rails_app"))
        world.pool.repositories[pinned.repo_id]["commit_sha"] = commit
        return await evaluate(
            world.pool, world.driver, world.database, [dataset], **world.search_options
        )

    return asyncio.run(_run())


def test_question_files_cover_every_kind() -> None:
    datasets = load_datasets()
    questions = [question for dataset in datasets for question in dataset.questions]
    kinds = Counter(question.kind for question in questions)

    assert [len(dataset.questions) for dataset in datasets] == [10, 10, 10]
    assert len({question.id for question in questions}) == 30
    assert set(kinds) == set(get_args(Kind))
    assert kinds["unanswerable"] >= 3
    assert kinds["plan"] >= 4


@pytest.mark.parametrize(
    "changes",
    [
        {"expected": []},
        {"kind": "unanswerable"},
        {"kind": "follow_up"},
        {"previous": "How are jobs saved?"},
        {"expected": ["a.rb", "a.rb"]},
        {"facts": []},
        {"facts": [{"text": "No lines", "evidence": "a.rb"}]},
        {"kind": "other"},
    ],
)
def test_inconsistent_questions_are_rejected(changes: dict[str, Any]) -> None:
    valid = {
        "id": "job-1",
        "kind": "locate",
        "question": "Where is the job model?",
        "expected": ["app/models/job.rb"],
        "facts": [FACT],
    }
    Question(**valid)

    with pytest.raises(ValidationError):
        Question(**{**valid, **changes})


def test_follow_up_searches_with_the_previous_question() -> None:
    question = Question(
        id="job-1",
        kind="follow_up",
        previous="How are jobs saved?",
        question="And deleted?",
        expected=("app/models/job.rb",),
        facts=(FACT,),
    )

    assert question.search_text == "How are jobs saved? And deleted?"


@pytest.mark.parametrize(
    ("expected", "name", "found"),
    [
        ("a.rb", "a.rb", True),
        ("a.rb", "a.rb::Job.save", True),
        ("a.rb", "b/a.rb", False),
        ("a.rb::Job", "a.rb::Job", True),
        ("a.rb::Job", "a.rb::Job.save", True),
        ("a.rb::Job", "a.rb::Job::Row", True),
        ("a.rb::Job", "a.rb::JobList", False),
        ("a.rb::Job", "a.rb", False),
        ("a.rb::Job.save", "a.rb::Job", False),
    ],
)
def test_matches_files_and_symbols(expected: str, name: str, found: bool) -> None:
    assert matches(expected, Hit(name, name.partition("::")[0])) is found


def test_score_by_hand() -> None:
    hits = [Hit("x.rb", "x.rb"), Hit("a.rb::Other", "a.rb"), Hit("b.rb::B.run", "b.rb")]

    found = score(["a.rb::A", "b.rb::B", "c.rb", "b.rb::Z"], hits)

    # Only `b.rb::B` is found, at rank 3. Files a and b are found, and c is not.
    assert found.recall == pytest.approx(1 / 4)
    assert found.reciprocal_rank == pytest.approx(1 / 3)
    assert found.file_recall == pytest.approx(2 / 3)
    assert found.missed == ("a.rb::A", "c.rb", "b.rb::Z")


def test_score_ignores_hits_after_the_top_ten() -> None:
    hits = [Hit(f"{number}.rb", f"{number}.rb") for number in range(11)]

    assert score(["9.rb"], hits).reciprocal_rank == pytest.approx(1 / 10)
    assert score(["10.rb"], hits) == Score(0.0, 0.0, 0.0, ("10.rb",))


def test_score_needs_something_expected() -> None:
    with pytest.raises(ValueError):
        score([], [])


def test_average_counts_every_question_the_same() -> None:
    assert average([Score(1.0, 0.5, 1.0, ()), Score(0.0, 0.0, 0.5, ("a.rb",))]) == (0.5, 0.25, 0.75)


def test_run_reports_every_mode_without_source_text() -> None:
    report = _evaluate(_dataset(["app/models/job.rb::Job"]))

    assert "1 questions scored on their top 10 hits. 1 unanswerable" in report
    assert "| hybrid | 1.000 |" in report
    assert all(f"| {mode} |" in report for mode in MODES)
    assert "| job-1 | 1 |" in report
    assert COMMIT in report
    source_lines = {
        line.strip()
        for text in fixture_files("rails_app").values()
        for line in text.splitlines()
        if len(line.strip()) > 10
    }
    assert not [line for line in source_lines if line in report]


def test_missing_repo_prints_the_ingest_request() -> None:
    with pytest.raises(EvalError, match="POST /api/v1/ingest") as raised:
        _evaluate(_dataset(["app/models/job.rb"]), repo="other")

    assert '"git_url": "https://example.com/rails_app.git"' in str(raised.value)


def test_wrong_commit_is_rejected() -> None:
    with pytest.raises(EvalError, match="its answers were written for"):
        _evaluate(_dataset(["app/models/job.rb"]), commit="b" * 40)


@pytest.mark.parametrize(
    ("expected", "evidence", "problem"),
    [
        ("app/models/job.rb::Missing", FACT["evidence"], "no app/models/job.rb::Missing"),
        ("app/models/missing.rb", FACT["evidence"], "no app/models/missing.rb"),
        ("app/models/job.rb", "app/models/job.rb:1-9999", "no lines app/models/job.rb:1-9999"),
        ("app/models/job.rb", "app/models/missing.rb:1-2", "no lines app/models/missing.rb:1-2"),
    ],
)
def test_wrong_answers_are_rejected(expected: str, evidence: str, problem: str) -> None:
    with pytest.raises(EvalError, match=problem):
        _evaluate(_dataset([expected], evidence))


def test_vectors_must_load() -> None:

    class BrokenEmbedder:
        dimensions = 384

        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            raise EmbeddingError("no model")

    async def _run() -> None:
        world = World()
        pinned = await world.add("rails_app", fixture_files("rails_app"))
        world.pool.repositories[pinned.repo_id]["commit_sha"] = COMMIT
        options = {**world.search_options, "embedder": BrokenEmbedder()}
        await evaluate(
            world.pool,
            world.driver,
            world.database,
            [_dataset(["app/models/job.rb"])],
            **options,
        )

    with pytest.raises(EvalError, match="embedding model"):
        asyncio.run(_run())
