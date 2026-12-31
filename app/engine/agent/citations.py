"""Check a draft against the evidence registry, and turn its evidence ids into citations."""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from app.engine.agent.answer import (
    Answer,
    Basis,
    Citation,
    Draft,
    FlowStep,
    FlowStepArguments,
    at_most,
    one_lower,
)
from app.engine.agent.evidence import Evidence, EvidenceRegistry
from app.engine.agent.render import clip, safe_name
from app.engine.git.urls import source_url
from app.engine.retrieval.scope import PinnedRepo

MAX_PROBLEMS = 8

# A fenced block, which runs to the end if it is not closed, or an inline code span.
_CODE = re.compile(
    r"^[ \t>]*(`{3,}|~{3,})[^`\n]*\n.*?(?:^[ \t>]*\1[`~]*[ \t]*$|\Z)"
    r"|(?<!`)(`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)\2(?!`)",
    re.MULTILINE | re.DOTALL,
)
# Each of these takes one space before it, and a link target after it, which would be made up.
_MARKER = re.compile(r"([ \t]?)\[\s*(E\d+(?!\w)[^\[\]\n]*)\](?:\([^\s()]*\))?")
_ROUND_MARKER = re.compile(r"([ \t]?)(?<!\])\(\s*(E\d+(?!\w)[^()\[\]\n]*)\)")
_NUMBER = re.compile(
    r"([ \t]?)((?:[\w.]{0,80}\w)?)((?:\[[1-9]\d{0,2}(?:\s*[,\u2013-]\s*\d{1,3})*\])+)"
    r"(?:\([^\s()]*\))?"
)
_CITED = re.compile(r"([ \t]?)\[(\d{1,3})\]")
_CITED_ALONE = re.compile(r"(?<!\w)([ \t]?)\[(\d{1,3})\]")
_MARKER_IN_CODE = re.compile(r"[ \t]?(?<![\w\])])\[\s*(E\d+(?!\w)[^\[\]\n]*)\]")
_SEPARATOR = re.compile(r"\s*(?:[,;&]|\band\b)\s*|\s+")
_ITEM = re.compile(r"(E\d+)(?::L?(\d{1,9})(?:[\u2013-]L?(\d{1,9}))?)?")
# At the start of a line, `[1]: text` would define a link in Markdown and not be shown.
_DEFINITION = re.compile(r"^([ \t>*+-]*(?:\[\d+\])+):", re.MULTILINE)


@dataclass(frozen=True)
class Grounded:
    """`answer` is always safe to show. `problems` tell the model what had to be repaired."""

    answer: Answer
    problems: tuple[str, ...]


@dataclass(frozen=True)
class Place:
    """The cited part of some evidence."""

    evidence: Evidence
    start_line: int
    end_line: int


def ground(draft: Draft, evidence: EvidenceRegistry, aliases: Mapping[PinnedRepo, str]) -> Grounded:
    return Grounding(evidence, aliases).run(draft)


def cited_places(draft: Draft, evidence: EvidenceRegistry) -> dict[str, Place]:
    """What a draft cites, by the ids it uses, in order of first use."""
    grounding = Grounding(evidence, {})
    grounding.run(draft)
    return grounding.places


def with_evidence_ids(text: str, refs: Sequence[str | None], *, after_words: bool = True) -> str:
    """Turn citation numbers back into evidence ids. A number whose evidence is gone is removed.

    In checked text every other number in brackets was removed or put in backticks. In a user's own
    text, `items[1]` is code, so `after_words` is then false.
    """

    def replace(match: re.Match[str]) -> str:
        number = int(match[2])
        if not 1 <= number <= len(refs):
            return match[0]
        ref = refs[number - 1]
        return f"{match[1]}[{ref}]" if ref else ""

    pattern = _CITED if after_words else _CITED_ALONE
    return _outside_code(text, lambda prose: pattern.sub(replace, prose))


def keep_known_ids(text: str, evidence: EvidenceRegistry) -> str:
    """Remove the ids of evidence that no longer exists."""

    def replace(match: re.Match[str]) -> str:
        items = [item for item in _SEPARATOR.split(match[2].strip()) if item]
        kept = [item for item in items if evidence.get(item.partition(":")[0])]
        return f"{match[1]}[{', '.join(kept)}]" if kept else ""

    return _outside_code(text, lambda prose: _MARKER.sub(replace, prose))


def _outside_code(text: str, change: Callable[[str], str]) -> str:
    parts: list[str] = []
    position = 0
    for match in _CODE.finditer(text):
        parts += [change(text[position : match.start()]), match.group(0)]
        position = match.end()
    return "".join([*parts, change(text[position:])])


def without_markers(text: str) -> str:
    text = _ROUND_MARKER.sub("", _MARKER.sub("", text))
    return _NUMBER.sub(lambda match: f"{match[1]}{match[2]}" if match[2] else "", text).strip()


class Grounding:
    """One numbering of citations, shared by every text of an answer or plan."""

    def __init__(self, evidence: EvidenceRegistry, aliases: Mapping[PinnedRepo, str]) -> None:
        self.places: dict[str, Place] = {}
        self._evidence = evidence
        self._aliases = aliases
        self._citations: dict[tuple[PinnedRepo, str, int, int], Citation] = {}
        self._problems: dict[str, None] = {}
        self._limitations: list[str] = []

    def run(self, draft: Draft) -> Grounded:
        text = self.rewrite(draft.text)
        cited = [self._step_places(order, step) for order, step in enumerate(draft.flow, 1)]
        flow = [
            FlowStep(
                order,
                self.rewrite(step.description),
                self._numbers(places),
                self._supported_basis(step.basis, places),
            )
            for order, (step, places) in enumerate(zip(draft.flow, cited, strict=True), 1)
        ]
        limitations = [self.rewrite(item) for item in draft.limitations]
        if self._problems:
            self._limitations.append(
                "Some citations were missing or did not match the code that was read."
            )
        self._check_repos(flow, cited)

        confidence = draft.confidence
        if draft.kind == "answer" and not self._citations:
            self._problem("The answer cites no evidence. Put an id such as [E7] after each claim.")
            self._limitations.append("No source lines back this answer.")
            confidence = "low"
        elif self._problems:
            confidence = one_lower(confidence)
        for basis, note in (
            ("graph_heuristic", "a link that was guessed from names"),
            ("inferred", "a conclusion that the code does not state"),
        ):
            orders = [step.order for step in flow if step.basis == basis]
            if orders:
                confidence = at_most(confidence, "medium")
                verb = "rests" if len(orders) == 1 else "rest"
                self._limitations.append(f"{_name_steps(orders)} {verb} on {note}.")

        answer = Answer(
            draft.kind,
            text or "The answer had no text that could be kept.",
            confidence,
            tuple(item for item in (*limitations, *self._limitations) if item),
            draft.stop_reason,
            tuple(flow),
            self.citations,
        )
        return Grounded(answer, tuple(self._problems)[:MAX_PROBLEMS])

    @property
    def problems(self) -> tuple[str, ...]:
        return tuple(self._problems)

    @property
    def citations(self) -> tuple[Citation, ...]:
        return tuple(self._citations.values())

    def clean_code(self, code: str) -> str:
        """Remove our ids from suggested code, where they mean nothing."""
        return _MARKER_IN_CODE.sub(
            lambda match: "" if self._is_known(match.group(1)) else match.group(0), code
        )

    def _problem(self, text: str) -> None:
        self._problems[text] = None

    # --- Markers in text ---

    def rewrite(self, text: str) -> str:
        """Replace evidence ids with citation numbers, and remove what cannot be cited."""
        parts: list[str] = []
        position = 0
        for match in _CODE.finditer(text):
            parts += [self._prose(text[position : match.start()]), self._code(match)]
            position = match.end()
        parts.append(self._prose(text[position:]))
        return "".join(parts).strip()

    def _prose(self, text: str) -> str:
        # Numbers go first, because afterwards ours look the same.
        text = _NUMBER.sub(self._drop_number, text)
        text = _MARKER.sub(self._replace_marker, text)
        text = _ROUND_MARKER.sub(self._replace_round_marker, text)
        return _DEFINITION.sub(r"\1 :", text)

    def _drop_number(self, match: re.Match[str]) -> str:
        space, word, number = match.groups()
        self._problem(
            f"{clip(number, 40)} is not an evidence id. Cite ids such as [E7], and put code such "
            "as items[1] in backticks."
        )
        return f"{space}`{word}{number}`" if word else ""

    def _replace_marker(self, match: re.Match[str]) -> str:
        space, body = match.groups()
        numbers = self._numbers(self._read_ids(body))
        return space + "".join(f"[{number}]" for number in numbers) if numbers else ""

    def _replace_round_marker(self, match: re.Match[str]) -> str:
        # Round brackets are ordinary prose unless everything in them is an id we gave out.
        return self._replace_marker(match) if self._is_known(match.group(2)) else match.group(0)

    def _code(self, match: re.Match[str]) -> str:
        code = match.group(0)
        if match.group(2) and _MARKER.fullmatch(code.strip("`").strip()):
            return self._prose(code.strip("`").strip())
        return _MARKER_IN_CODE.sub(self._drop_from_code, code)

    def _drop_from_code(self, match: re.Match[str]) -> str:
        # The repo's own code may hold something like `[E1]`, so only our ids count.
        if not self._is_known(match.group(1)):
            return match.group(0)
        self._problem(f"[{clip(match.group(1), 40)}] is inside code. Put it in the text instead.")
        return ""

    # --- Evidence ids ---

    def _is_known(self, body: str) -> bool:
        items = [_ITEM.fullmatch(item) for item in _SEPARATOR.split(body.strip())]
        return all(item and self._evidence.get(item[1]) for item in items)

    def _read_ids(self, body: str, where: str = "") -> list[Place]:
        items = [item for item in _SEPARATOR.split(body.strip()) if item]
        return [place for item in items if (place := self._read_id(item, where)) is not None]

    def _read_id(self, item: str, where: str) -> Place | None:
        shown = clip(safe_name(item), 40)
        match = _ITEM.fullmatch(item)
        if match is None:
            self._problem(f"{where}{shown} cannot be read. Write [E7], [E7, E9], or [E7:40-52].")
            return None
        found = self._evidence.get(match[1])
        if found is None:
            self._problem(f"{where}{shown} does not exist. Use only ids from the tool results.")
            return None
        start = int(match[2]) if match[2] else found.start_line
        end = int(match[3]) if match[3] else start if match[2] else found.end_line
        if not found.start_line <= start <= end <= found.end_line:
            self._problem(
                f"{where}{shown} is outside {found.id}, which is lines "
                f"{found.start_line}-{found.end_line} of {safe_name(found.path)}."
            )
            return None
        return self.places.setdefault(item, Place(found, start, end))

    def _numbers(self, places: Sequence[Place]) -> tuple[int, ...]:
        return tuple(dict.fromkeys(self._cite(place).id for place in places))

    def _cite(self, place: Place) -> Citation:
        found, start, end = place.evidence, place.start_line, place.end_line
        repo, key = found.repo, (found.repo, found.path, start, end)
        if key not in self._citations:
            symbol = found.symbol.removeprefix(f"{found.path}::") if found.symbol else None
            url = source_url(repo.git_url, repo.commit_sha, found.path, start, end)
            self._citations[key] = Citation(
                len(self._citations) + 1,
                repo.repo_id,
                repo.commit_sha,
                found.path,
                start,
                end,
                symbol,
                url,
            )
        return self._citations[key]

    # --- Flow steps ---

    def _step_places(self, order: int, step: FlowStepArguments) -> list[Place]:
        where = f"Flow step {order}: "
        places = [
            place for item in step.evidence for place in self._read_ids(item.strip("[]()"), where)
        ]
        if not places:
            self._problem(f"{where}it has no valid evidence id.")
        return places

    def _supported_basis(self, basis: Basis, places: Sequence[Place]) -> Basis:
        """Lower a basis that claims more than its evidence shows."""
        if not places:
            return "inferred"
        if basis in ("graph_heuristic", "inferred"):
            return basis
        links = [self._evidence.has_exact_link(place.evidence.id) for place in places]
        unread = [
            is_exact
            for place, is_exact in zip(places, links, strict=True)
            if not self._evidence.was_read(
                place.evidence.repo, place.evidence.path, place.start_line, place.end_line
            )
        ]
        if unread:
            return "graph_exact" if all(unread) else "graph_heuristic"
        return basis if any(links) else "code"

    def _check_repos(self, flow: list[FlowStep], cited: Sequence[Sequence[Place]]) -> None:
        """A step that connects two repos is a conclusion, and needs lines from both."""
        previous: set[PinnedRepo] = set()
        for position, places in enumerate(cited):
            repos = {place.evidence.repo for place in places}
            if not repos:
                continue
            moves = bool(previous) and not repos & previous
            step = flow[position]
            if moves:
                names = " and ".join(
                    safe_name(self._aliases.get(repo, repo.name)) for repo in (*previous, *repos)
                )
                self._problem(
                    f"Flow step {step.order} moves between {names}. Cite lines from both repos in "
                    "that step, with basis inferred."
                )
                self._limitations.append(
                    f"The link between the repos at step {step.order} is not shown on both sides."
                )
            elif len(repos) > 1 and step.basis != "inferred":
                self._problem(
                    f"Flow step {step.order} connects two repos, so its basis must be inferred."
                )
            if moves or len(repos) > 1:
                flow[position] = FlowStep(step.order, step.description, step.citations, "inferred")
            previous = repos


def _name_steps(orders: Sequence[int]) -> str:
    if len(orders) == 1:
        return f"Step {orders[0]}"
    return f"Steps {', '.join(map(str, orders[:-1]))} and {orders[-1]}"
