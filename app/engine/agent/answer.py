"""How an investigation ends: the two finishing tools and what they produce."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, StringConstraints

from app.connectors.llm.base import Tool, ToolCall
from app.engine.agent.arguments import (
    Arguments,
    Name,
    Names,
    as_list,
    portable_schema,
    read_call,
)

MAX_ANSWER_CHARS = 20_000
MAX_LIMITATIONS = 10
MAX_QUESTIONS = 3

AnswerKind = Literal["answer", "not_found"]
Confidence = Literal["high", "medium", "low"]
StopReason = Literal["answered", "budget_exhausted"]


class SubmitAnswerArguments(Arguments):
    kind: AnswerKind = Field(
        description="answer, or not_found when the repo does not contain what was asked about"
    )
    answer: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_ANSWER_CHARS),
    ] = Field(
        description="The full answer in Markdown. Put the evidence id after each claim, as in "
        "[E7]. For not_found, say what you searched for and where."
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
    """An answer whose evidence ids are not checked yet."""

    kind: AnswerKind
    text: str
    confidence: Confidence
    limitations: tuple[str, ...] = ()
    stop_reason: StopReason = "answered"


@dataclass(frozen=True)
class Clarification:
    questions: tuple[UserQuestion, ...]
    stop_reason: Literal["needs_input"] = "needs_input"


def read_answer(call: ToolCall, stop_reason: StopReason) -> Draft:
    """Raise ToolInputError if the submission does not have the right shape."""
    given = read_call(call, SubmitAnswerArguments)
    return Draft(given.kind, given.answer, given.confidence, tuple(given.limitations), stop_reason)


def read_questions(call: ToolCall) -> Clarification:
    return Clarification(tuple(read_call(call, AskUserArguments).questions))


def text_draft(text: str, stop_reason: StopReason, limitations: Sequence[str] = ()) -> Draft:
    """Use an answer that did not come through a valid submission."""
    return Draft("answer", text.strip()[:MAX_ANSWER_CHARS], "low", tuple(limitations), stop_reason)
