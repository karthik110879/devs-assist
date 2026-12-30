"""Write retrieval scores as Markdown. Reports hold names and question ids, never source text."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from app.engine.graph.schema import INDEX_VERSION
from app.engine.retrieval import search
from evals.dataset import Dataset, Question
from evals.metrics import TOP, Score, average


@dataclass(frozen=True)
class QuestionResult:
    """`scores` holds one score per search mode."""

    dataset: Dataset
    question: Question
    scores: Mapping[str, Score]


def render_report(
    datasets: Sequence[Dataset],
    results: Sequence[QuestionResult],
    modes: Mapping[str, Sequence[str]],
    embedding_model: str,
) -> str:
    skipped = sum(len(dataset.questions) for dataset in datasets) - len(results)
    lines = [
        "# Retrieval report",
        "",
        f"{len(results)} questions scored on their top {TOP} hits. {skipped} unanswerable questions"
        " have nothing to find, so they are not scored here.",
        "",
        f"- **recall@{TOP}**: share of the expected files and symbols that were found.",
        "- **MRR**: 1 divided by the rank of the first correct hit, or 0 if there is none.",
        f"- **file recall@{TOP}**: share of the expected files that were found, whatever the"
        " symbol.",
        "",
        "## Totals",
        "",
        *_table(
            ["Search", f"recall@{TOP}", "MRR", f"file recall@{TOP}"],
            [
                [mode, *_numbers(average(result.scores[mode] for result in results))]
                for mode in modes
            ],
        ),
        "",
        f"## recall@{TOP} by kind",
        "",
        *_recall_by(results, modes, "Kind", lambda result: result.question.kind),
        "",
        f"## recall@{TOP} by repo",
        "",
        *_recall_by(results, modes, "Repo", lambda result: result.dataset.name),
        "",
        f"## recall@{TOP} by question",
        "",
        *_recall_by(results, modes, "Question", lambda result: result.question.id),
        "",
        "## Missed by hybrid",
        "",
        *_misses(results),
        "",
        "## Setup",
        "",
        *_table(
            ["Repo", "Tag", "Commit"],
            [[item.repo.git_url, item.repo.branch, f"`{item.repo.commit}`"] for item in datasets],
        ),
        "",
        *(f"- {mode}: {', '.join(signals)}" for mode, signals in modes.items()),
        f"- Embedding model: `{embedding_model}`",
        f"- Index version: {INDEX_VERSION}",
        f"- Weights: {', '.join(f'{k} {v}' for k, v in search.SIGNAL_WEIGHTS.items())}",
        f"- Rank constant {search.RANK_CONSTANT}, {search.SIGNAL_LIMIT} results per signal,"
        f" minimum score share {search.MIN_SCORE_SHARE}, test file factor"
        f" {search.TEST_FILE_FACTOR}",
        "",
    ]
    return "\n".join(lines)


def _recall_by(
    results: Sequence[QuestionResult],
    modes: Mapping[str, Sequence[str]],
    title: str,
    group: Callable[[QuestionResult], str],
) -> list[str]:
    groups: dict[str, list[QuestionResult]] = {}
    for result in results:
        groups.setdefault(group(result), []).append(result)
    rows = [
        [
            name,
            str(len(found)),
            *(f"{average(result.scores[mode] for result in found)[0]:.2f}" for mode in modes),
        ]
        for name, found in groups.items()
    ]
    return _table([title, "Questions", *modes], rows)


def _misses(results: Sequence[QuestionResult]) -> list[str]:
    lines = [
        f"- {result.question.id}: {', '.join(f'`{item}`' for item in missed)}"
        for result in results
        if (missed := result.scores["hybrid"].missed)
    ]
    return lines or ["Nothing."]


def _numbers(values: Sequence[float]) -> list[str]:
    return [f"{value:.3f}" for value in values]


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    return [f"| {' | '.join(row)} |" for row in (header, ["---"] * len(header), *rows)]
