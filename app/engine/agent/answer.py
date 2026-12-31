"""How an investigation ends: the two finishing tools and what they produce."""

from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from typing import Annotated, Any, Literal, get_args
from uuid import UUID

from pydantic import BeforeValidator, Field, StringConstraints, TypeAdapter

from app.connectors.llm.base import ChatModel, Tool, ToolCall
from app.engine.agent.arguments import (
    Arguments,
    Confidence,
    Name,
    Names,
    as_list,
    portable_schema,
    read_call,
)
from app.engine.agent.plan import Plan

MAX_ANSWER_CHARS = 20_000
MAX_LIMITATIONS = 10
MAX_QUESTIONS = 3
MAX_FLOW_STEPS = 20

AnswerKind = Literal["answer", "not_found"]
Basis = Literal["code", "graph_exact", "graph_heuristic", "inferred"]
StopReason = Literal["answered", "budget_exhausted"]


class FlowStepArguments(Arguments):
    description: Name = Field(description="What happens in this step, in one or two sentences")
    evidence: Names = Field(description="Evidence ids that show this step, such as E7 or E7:40-52")
    basis: Basis = Field(
        description="How you know. code: you read the lines that do it. graph_exact: a link marked "
        "exact. graph_heuristic: a link marked heuristic that you could not confirm by reading. "
        "inferred: your own conclusion, and always this for a step between two repos."
    )


class SubmitAnswerArguments(Arguments):
    kind: AnswerKind = Field(
        description="answer, or not_found when the repo does not contain what was asked about"
    )
    answer: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_ANSWER_CHARS),
    ] = Field(
        description="The full answer in Markdown. Put the evidence id after each claim, as in "
        "[E7], or [E7:40-52] for some of its lines. For not_found, say what you searched for "
        "and where."
    )
    confidence: Confidence = Field(
        description="high: you read all the code involved. medium: a small part is inferred. "
        "low: important parts are unconfirmed."
    )
    limitations: Annotated[list[Name], BeforeValidator(as_list)] = Field(
        default=[],
        max_length=MAX_LIMITATIONS,
        description="What you could not confirm or did not check. Leave out if nothing.",
    )
    flow: list[FlowStepArguments] = Field(
        default=[],
        max_length=MAX_FLOW_STEPS,
        description=f"Up to {MAX_FLOW_STEPS} steps in the order they happen, for a question about "
        "what happens when something runs. Leave out for other questions.",
    )


class UserQuestion(Arguments):
    question: Name = Field(description="One question, understandable on its own")
    options: Names = Field(
        min_length=2,
        max_length=4,
        description="2 to 4 possible answers. Put the one you recommend first.",
    )


class AskUserArguments(Arguments):
    questions: list[UserQuestion] = Field(
        min_length=1,
        max_length=MAX_QUESTIONS,
        description=f"1 to {MAX_QUESTIONS} questions, the most important first",
    )


SUBMIT_ANSWER = Tool(
    "submit_answer",
    "Give the final answer and end the investigation. Use it as soon as the evidence answers the "
    "question. This is the only way to answer: text outside this tool is not shown to the user. "
    "Call it alone, because other calls beside it are not run.",
    portable_schema(SubmitAnswerArguments),
)
ASK_USER = Tool(
    "ask_user",
    "Ask the user to choose, and end the investigation until they reply. Use it only when the "
    "question has several meanings that lead to different answers and the code cannot settle "
    "which one is meant. Look at the code first, and never ask for something you can look up.",
    portable_schema(AskUserArguments),
)


@dataclass(frozen=True)
class Draft:
    """An answer as the model wrote it. Its evidence ids are not checked yet."""

    kind: AnswerKind
    text: str
    confidence: Confidence
    limitations: tuple[str, ...] = ()
    stop_reason: StopReason = "answered"
    flow: tuple[FlowStepArguments, ...] = ()


@dataclass(frozen=True)
class Citation:
    """Lines the model was shown, at the commit they were read from."""

    id: int
    repo_id: UUID
    commit_sha: str | None
    path: str
    start_line: int
    end_line: int
    symbol: str | None
    url: str | None


@dataclass(frozen=True)
class FlowStep:
    order: int
    description: str
    citations: tuple[int, ...]
    basis: Basis


@dataclass(frozen=True)
class Answer:
    """A checked answer or plan. Every `[1]` in its texts is the id of one of its citations."""

    kind: AnswerKind | Literal["plan"]
    text: str
    confidence: Confidence
    limitations: tuple[str, ...] = ()
    stop_reason: StopReason = "answered"
    flow: tuple[FlowStep, ...] = ()
    citations: tuple[Citation, ...] = ()
    plan: Plan | None = None
    """Set for a plan, whose Markdown form is then in `text`."""


@dataclass(frozen=True)
class Clarification:
    questions: tuple[UserQuestion, ...]
    stop_reason: Literal["needs_input"] = "needs_input"
    limitations: tuple[str, ...] = ()


@dataclass
class RunUsage:
    turns: int = 0
    """Model requests, counting retries."""
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


_ANSWER = TypeAdapter(Answer)


def result_json(
    ending: Answer | Clarification, usage: RunUsage, model: ChatModel
) -> dict[str, Any]:
    """The `result` object of the query contract."""
    result: dict[str, Any] = {
        "kind": "clarification",
        "answer": None,
        "flow": [],
        "plan": None,
        "clarifications": [],
        "citations": [],
        "confidence": None,
        "limitations": list(ending.limitations),
    }
    if isinstance(ending, Answer):
        given = _ANSWER.dump_python(ending, mode="json")
        result |= {key: given[key] for key in result if key in given}
        result["answer"] = ending.text
    else:
        result["clarifications"] = [item.model_dump() for item in ending.questions]
    result["usage"] = {
        **asdict(usage),
        "stop_reason": ending.stop_reason,
        "provider": model.provider,
        "model": model.model,
    }
    return result


def read_answer(call: ToolCall, stop_reason: StopReason) -> Draft:
    """Raise ToolInputError if the submission does not have the right shape."""
    given = read_call(call, SubmitAnswerArguments)
    return Draft(
        given.kind,
        given.answer,
        given.confidence,
        tuple(given.limitations),
        stop_reason,
        tuple(given.flow),
    )


def read_questions(call: ToolCall) -> Clarification:
    return Clarification(tuple(read_call(call, AskUserArguments).questions))


def text_draft(text: str, stop_reason: StopReason, limitations: Sequence[str] = ()) -> Draft:
    """Use an answer that did not come through a valid submission."""
    return Draft("answer", text.strip()[:MAX_ANSWER_CHARS], "low", tuple(limitations), stop_reason)


def at_most(confidence: Confidence, limit: Confidence) -> Confidence:
    levels = get_args(Confidence)
    return max(confidence, limit, key=levels.index)


def one_lower(confidence: Confidence) -> Confidence:
    return "medium" if confidence == "high" else "low"


def weaken(answer: Answer, confidence: Confidence, *limitations: str) -> Answer:
    """Add limitations, and lower the confidence to at most this level."""
    return replace(
        answer,
        confidence=at_most(answer.confidence, confidence),
        limitations=(*answer.limitations, *limitations),
    )
