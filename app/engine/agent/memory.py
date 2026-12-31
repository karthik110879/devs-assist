"""What a conversation keeps between turns, and what it tells the next run.

A `Memory` is our own text and places in the code. It holds no provider messages and no source
lines, so a conversation can go on after the provider changes, and code is always read again.
"""

import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from pydantic import TypeAdapter

from app.engine.agent import prompts
from app.engine.agent.answer import Answer, Clarification, UserQuestion
from app.engine.agent.arguments import Confidence
from app.engine.agent.citations import keep_known_ids, with_evidence_ids
from app.engine.agent.context import saved_work
from app.engine.agent.evidence import Evidence, SavedEvidence
from app.engine.agent.plan import Plan, render_plan, rewrite_texts
from app.engine.agent.render import clip
from app.engine.agent.tools import Notes, Toolbox
from app.engine.retrieval.scope import PinnedRepo, same_ingest

MAX_ASK_ROUNDS = 2
MAX_TURNS = 20
# These turns keep their full text. Older ones are shortened.
RECENT_TURNS = 2
MAX_EVIDENCE = 200
MAX_TURN_CHARS = 8_000
MAX_QUESTION_CHARS = 2_000
SHORT_QUESTION_CHARS = 300
SHORT_TURN_CHARS = 600
SHORT_CITATIONS = 5
MAX_TURNS_CHARS = 24_000
MAX_PLAN_CHARS = 60_000
MAX_EARLIER_QUESTIONS = 5

_ID = re.compile(r"\bE\d+\b")


@dataclass(frozen=True)
class Turn:
    """One finished question. Its texts hold evidence ids instead of citation numbers."""

    question: str
    kind: Literal["answer", "not_found", "plan"]
    text: str
    confidence: Confidence
    limitations: tuple[str, ...] = ()
    cited: tuple[str | None, ...] = ()
    """What the user saw as [1], [2], and so on, such as `E7:40-52`."""
    is_older: bool = False
    """A repo was ingested again after this turn."""


@dataclass(frozen=True)
class Round:
    questions: tuple[UserQuestion, ...]
    reply: str


@dataclass(frozen=True)
class Pending:
    """An investigation that waits for the user's reply."""

    question: str
    questions: tuple[UserQuestion, ...]
    rounds: tuple[Round, ...] = ()
    is_planning: bool = False
    notes: Notes = Notes()
    searches: tuple[str, ...] = ()
    focus_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class Memory:
    repos: tuple[PinnedRepo, ...]
    evidence: SavedEvidence = SavedEvidence()
    turns: tuple[Turn, ...] = ()
    plan: Plan | None = None
    """The latest plan, with evidence ids."""
    plan_is_older: bool = False
    pending: Pending | None = None


_MEMORY = TypeAdapter(Memory)


def dump_memory(memory: Memory) -> dict[str, Any]:
    return _MEMORY.dump_python(memory, mode="json")


def load_memory(data: dict[str, Any]) -> Memory:
    return _MEMORY.validate_python(data)


class Conversation:
    """The earlier turns, as one run sees them. Creating it restores evidence into the toolbox."""

    def __init__(
        self,
        question: str,
        toolbox: Toolbox,
        memory: Memory | None,
        *,
        mode: str,
        focus_paths: Sequence[str],
    ) -> None:
        self._toolbox = toolbox
        self._mode = mode
        self._memory, self._changed = _restore(memory, toolbox)
        turns, pending = self._memory.turns, self._memory.pending
        if turns:
            question = with_evidence_ids(question, turns[-1].cited, after_words=False)
        self._question = question.strip()
        self._rounds: tuple[Round, ...] = ()
        if pending is not None:
            self._question = pending.question
            self._rounds = (*pending.rounds, Round(pending.questions, question.strip()))
            toolbox.notes = pending.notes
        self._pending = pending
        self.plan = self._memory.plan
        self.is_planning = pending is not None and pending.is_planning
        self.searches = pending.searches if pending else ()
        self.focus_paths = tuple(focus_paths) or (pending.focus_paths if pending else ())
        self.may_ask = len(self._rounds) < MAX_ASK_ROUNDS

    # --- What the model is told ---

    @property
    def request(self) -> str:
        """The question, with what was asked and replied about it."""
        if not self._rounds:
            return self._question
        return "\n\n".join(
            [self._question, *map(_describe_round, self._rounds), prompts.AFTER_REPLY]
        )

    @property
    def query(self) -> str:
        """What to search for first. A short follow-up means little without the last questions."""
        if self._rounds:
            return " ".join([self._question, *(item.reply for item in self._rounds)])
        earlier = [turn.question for turn in self._memory.turns[-RECENT_TURNS:]]
        return " ".join([self._question, *reversed(earlier)])

    def earlier(self) -> str:
        """The earlier turns and the latest plan, or an empty text for a first question."""
        parts = []
        if self._memory.turns:
            parts += [prompts.EARLIER_TURNS, *_describe_turns(self._memory.turns)]
            parts.append("End of the earlier turns.")
        if self.plan is not None:
            parts += self._describe_plan(self.plan)
        if self._pending is not None:
            parts.append(prompts.CONTINUED)
            parts += saved_work(self._toolbox)
        return "\n\n".join(parts)

    def code_to_show(self) -> list[Evidence]:
        """Code from earlier turns that this one most likely needs again."""
        evidence = self._toolbox.evidence
        wanted: list[Evidence | None] = []
        if self.plan is not None and self._mode != "answer":
            for step in self.plan.steps:
                for file in step.files:
                    if file.action == "modify":
                        wanted += evidence.code_in(file.repo_id, file.path)
        if self._memory.turns:
            cited = [ref for ref in self._memory.turns[-1].cited if ref]
            wanted += [evidence.get(ref.partition(":")[0]) for ref in cited]
        if self._pending is not None:
            wanted += [evidence.get(name) for name in _ids_in(self._pending.notes.findings)]
            wanted += [item for item in evidence.all()[::-1] if evidence.is_code(item.id)]
        return list(dict.fromkeys(item for item in wanted if item is not None))

    def for_review(self) -> str:
        """The request with the user's earlier messages, for a reviewer who sees nothing else."""
        earlier = [
            f"- {clip(' '.join(turn.question.split()), 500)}"
            for turn in self._memory.turns[-MAX_EARLIER_QUESTIONS:]
        ]
        if not earlier:
            return self.request
        return "\n".join([self.request, "", prompts.EARLIER_MESSAGES, *earlier])

    # --- What the run leaves behind ---

    def with_notices(self, ending: Answer | Clarification, is_planning: bool) -> Any:
        """Tell the user what of the earlier turns no longer holds or did not change."""
        notices = []
        if self._changed:
            names = " and ".join(self._changed)
            verb = "was" if len(self._changed) == 1 else "were"
            notices.append(
                f"{names} {verb} ingested again since the last turn, so code found earlier was "
                "not reused."
            )
        if isinstance(ending, Answer) and ending.kind != "plan" and is_planning and self.plan:
            notices.append("The earlier plan is unchanged.")
        return replace(ending, limitations=(*ending.limitations, *notices))

    def remember(
        self, ending: Answer | Clarification, *, is_planning: bool, searches: Collection[str]
    ) -> Memory:
        """What the next turn needs to know."""
        old, notes = self._memory, self._toolbox.notes
        repos = tuple(self._toolbox.aliases)
        if isinstance(ending, Clarification):
            pending = Pending(
                self._question,
                ending.questions,
                self._rounds,
                is_planning,
                notes,
                tuple(sorted(searches)),
                self.focus_paths,
            )
            memory = replace(old, repos=repos, pending=pending)
        else:
            turn, plan = self._finished_turn(ending)
            turns = (*old.turns, turn)[-MAX_TURNS:]
            older, recent = turns[:-RECENT_TURNS], turns[-RECENT_TURNS:]
            memory = Memory(
                repos,
                turns=(*map(_shortened, older), *recent),
                plan=plan or old.plan,
                plan_is_older=old.plan_is_older and plan is None,
            )
        return replace(
            memory, evidence=self._toolbox.evidence.save(self._needed(memory), MAX_EVIDENCE)
        )

    def _finished_turn(self, answer: Answer) -> tuple[Turn, Plan | None]:
        cited = tuple(self._toolbox.evidence.reference(item) for item in answer.citations)

        def back(text: str) -> str:
            return with_evidence_ids(text, cited)

        plan = rewrite_texts(answer.plan, back) if answer.plan else None
        text = _summary(plan) if plan else back(answer.text)
        asked = [
            f"{' '.join(item.question for item in found.questions)} Reply: {found.reply}"
            for found in self._rounds
        ]
        turn = Turn(
            clip("\n".join([self._question, *asked]), MAX_QUESTION_CHARS),
            answer.kind,
            _cut(text, MAX_TURN_CHARS),
            answer.confidence,
            tuple(map(back, answer.limitations)),
            cited,
        )
        return turn, plan

    def _needed(self, memory: Memory) -> list[str]:
        """Ids that the saved texts use, and code in the files that the plan changes."""
        texts: list[str] = []
        for turn in memory.turns:
            texts += [turn.text, *turn.limitations, *(ref for ref in turn.cited if ref)]
        if memory.pending is not None:
            texts += [*memory.pending.notes.findings, *memory.pending.notes.todo]
        needed = _ids_in(texts)
        if memory.plan is not None:
            needed += _ids_in([render_plan(_without_code(memory.plan), self._names)])
            for step in memory.plan.steps:
                for file in step.files:
                    code = self._toolbox.evidence.code_in(file.repo_id, file.path)
                    needed += [item.id for item in code]
        return needed

    # --- The latest plan ---

    @property
    def _names(self) -> dict[Any, str]:
        return {repo.repo_id: alias for repo, alias in self._toolbox.aliases.items()}

    def _describe_plan(self, plan: Plan) -> list[str]:
        head = prompts.LATEST_PLAN
        if self._memory.plan_is_older:
            head += prompts.PLAN_IS_OLDER
        if self._mode == "answer":
            return [head, _summary(plan), "End of the plan."]
        text = render_plan(plan, self._names)
        # Suggested code goes first, from the last step back, because it can be written again.
        for position in range(len(plan.steps) - 1, -1, -1):
            if len(text) <= MAX_PLAN_CHARS:
                break
            plan = _without_code(plan, from_step=position)
            text = render_plan(plan, self._names)
        return [head + prompts.REVISE_PLAN, _cut(text, MAX_PLAN_CHARS), "End of the plan."]


def _restore(memory: Memory | None, toolbox: Toolbox) -> tuple[Memory, tuple[str, ...]]:
    """The memory as it still holds today, and the names of repos that were ingested again."""
    repos = {repo.repo_id: repo for repo in toolbox.aliases}
    if memory is None:
        return Memory(tuple(toolbox.aliases)), ()
    if {repo.repo_id for repo in memory.repos} != set(repos):
        raise ValueError("Every turn of a conversation uses the same repos")
    changed = [
        repos[old.repo_id] for old in memory.repos if not same_ingest(old, repos[old.repo_id])
    ]
    evidence = toolbox.evidence
    evidence.restore(memory.evidence, [repo for repo in repos.values() if repo not in changed])

    def clean(text: str) -> str:
        return keep_known_ids(text, evidence)

    turns = tuple(
        replace(
            turn,
            text=clean(turn.text),
            limitations=tuple(map(clean, turn.limitations)),
            cited=tuple(
                ref if ref and evidence.get(ref.partition(":")[0]) else None for ref in turn.cited
            ),
            is_older=turn.is_older or bool(changed),
        )
        for turn in memory.turns
    )
    pending = memory.pending
    if pending is not None and changed:
        # Notes do not say which repo they are about.
        pending = replace(pending, notes=Notes(), searches=())
    restored = replace(
        memory,
        turns=turns,
        plan=rewrite_texts(memory.plan, clean) if memory.plan else None,
        plan_is_older=memory.plan is not None and (memory.plan_is_older or bool(changed)),
        pending=pending,
    )
    return restored, tuple(toolbox.aliases[repo] for repo in changed)


def _describe_turns(turns: Sequence[Turn]) -> list[str]:
    """The turns that fit, oldest first. The oldest are left out if there is no room."""
    parts: list[str] = []
    room = MAX_TURNS_CHARS
    for number, turn in reversed(list(enumerate(turns, start=1))):
        older = ", older code, so check its claims" if turn.is_older else ""
        lines = [
            f"Turn {number} ({turn.kind}, confidence {turn.confidence}{older})",
            f"User: {turn.question}",
            f"Result: {turn.text}",
            *(f"Limitation: {item}" for item in turn.limitations),
        ]
        text = "\n".join(lines)
        room -= len(text)
        if room < 0:
            break
        parts.append(text)
    return parts[::-1]


def _describe_round(found: Round) -> str:
    lines = ["You asked the user:"]
    for number, item in enumerate(found.questions, start=1):
        options = "; ".join(
            f"{letter}) {option}" for letter, option in zip("abcd", item.options, strict=False)
        )
        lines.append(f"{number}. {item.question} {options}")
    return "\n".join([*lines, f"The user replied: {found.reply}"])


def _summary(plan: Plan) -> str:
    steps = [f"{step.order}. {step.description}" for step in plan.steps]
    return "\n".join([f"Plan: {plan.title}", plan.goal, *(steps or ["No changes are needed."])])


def _shortened(turn: Turn) -> Turn:
    paragraphs = [item for item in turn.text.split("\n\n") if not item.lstrip().startswith("#")]
    text = turn.text if turn.kind == "plan" else (paragraphs or [turn.text])[0]
    return replace(
        turn,
        question=clip(turn.question, SHORT_QUESTION_CHARS),
        text=_cut(text, SHORT_TURN_CHARS),
        limitations=(),
        cited=turn.cited[:SHORT_CITATIONS],
    )


def _without_code(plan: Plan, from_step: int = 0) -> Plan:
    steps = tuple(
        replace(step, files=tuple(replace(file, code="") for file in step.files))
        if position >= from_step
        else step
        for position, step in enumerate(plan.steps)
    )
    return replace(plan, steps=steps)


def _cut(text: str, limit: int) -> str:
    """Shorten a text without leaving half an evidence id at its end."""
    if len(text) <= limit:
        return text
    return re.sub(r"\s*\[[^\]\n]*$", "", text[: limit - 3]) + "..."


def _ids_in(texts: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(name for text in texts for name in _ID.findall(text)))
