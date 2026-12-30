import pytest

from app.engine.graph.terms import (
    MAX_QUERY_TERMS,
    expand_text,
    lucene_terms,
    split_identifier,
)


@pytest.mark.parametrize(
    ("word", "parts"),
    [
        ("loadUserProfile", ["load", "User", "Profile"]),
        ("load_user_profile", ["load", "user", "profile"]),
        ("HTTPServerError", ["HTTP", "Server", "Error"]),
        ("parseHTML", ["parse", "HTML"]),
        ("MAX_RETRY_COUNT", ["MAX", "RETRY", "COUNT"]),
        ("__init__", ["init"]),
        ("oauth2Token", ["oauth2", "Token"]),
        ("élanVital", ["élan", "Vital"]),
        ("user", ["user"]),
        ("_", []),
    ],
)
def test_split_identifier(word: str, parts: list[str]) -> None:
    assert split_identifier(word) == parts


def test_expand_text_keeps_identifiers_and_drops_punctuation() -> None:
    assert expand_text("user.save(); loadUserProfile") == (
        "user save loadUserProfile load User Profile"
    )


@pytest.mark.parametrize(
    ("query", "terms"),
    [
        ("Where is the user profile loaded?", ["user", "profile", "loaded"]),
        ("loadUserProfile", ["loaduserprofile", "load", "user", "profile"]),
        ("user User USER", ["user"]),
        ("cat AND dog NOT bird", ["cat", "dog", "bird"]),
        (
            'repo_id:"x" OR *:* ~2 [a TO b] job^9 \\',
            ["repo_id", "repo", "id", "x", "2", "b", "job", "9"],
        ),
        ("what is this", ["what", "is", "this"]),
        ("  _ --- !!! ", []),
        ("", []),
    ],
)
def test_lucene_terms(query: str, terms: list[str]) -> None:
    assert lucene_terms(query) == terms


def test_lucene_terms_are_capped() -> None:
    assert len(lucene_terms(" ".join(f"word{number}" for number in range(100)))) == MAX_QUERY_TERMS
