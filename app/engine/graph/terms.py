"""Word splitting shared by the graph writer and keyword search."""

import re

MAX_QUERY_TERMS = 32
COMMON_WORDS = frozenset(
    "a an and are as at be been but by can could did do does for from had has have how i if in "
    "into is it its me my no not of on or our should so than that the their them then there "
    "these they this those to us was we were what when where which who why will with would "
    "you your".split()
)

_WORD = re.compile(r"\w+")


def split_identifier(word: str) -> list[str]:
    """Split camelCase, PascalCase, and snake_case. Digits stay with the letters before them."""
    parts: list[str] = []
    for piece in word.split("_"):
        start = 0
        for index in range(1, len(piece)):
            if not piece[index].isupper():
                continue
            ends_lower = not piece[index - 1].isupper()
            # In `HTTPServer`, the last capital of the run starts the next word.
            starts_word = index + 1 < len(piece) and piece[index + 1].islower()
            if ends_lower or starts_word:
                parts.append(piece[start:index])
                start = index
        if piece:
            parts.append(piece[start:])
    return parts


def expand_text(text: str) -> str:
    """Return the words of a text, each identifier followed by its parts.

    Punctuation is dropped because the index analyzer keeps text like `user.save` as one word.
    """
    words: list[str] = []
    for word in _WORD.findall(text):
        words.append(word)
        parts = split_identifier(word)
        if parts != [word]:
            words.extend(parts)
    return " ".join(words)


def lucene_terms(query: str) -> list[str]:
    """Extract lowercase search terms that contain no Lucene syntax."""
    terms = dict.fromkeys(
        word.lower()
        for word in expand_text(query).split()
        if any(character.isalnum() for character in word)
    )
    specific = [term for term in terms if term not in COMMON_WORDS]
    return (specific or list(terms))[:MAX_QUERY_TERMS]
