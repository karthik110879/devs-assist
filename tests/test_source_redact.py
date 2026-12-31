import json
import time

import pytest

from app.engine.source.redact import mask_config_secrets


@pytest.mark.parametrize(
    ("language", "source", "expected"),
    [
        # YAML
        ("yaml", "password: hunter2", "password: ***"),
        ("yaml", "  db_password: 'hunter2'  # old one", "  db_password: '***'"),
        ("yaml", '"api-key": "hunter2"', '"api-key": "***"'),
        ("yaml", ":secret_token: hunter2", ":secret_token: ***"),
        ("yaml", "- token: hunter2", "- token: ***"),
        ("yaml", "# password: hunter2", "# password: ***"),
        ("yaml", "db: {user: app, password: hunter2}", "db: {user: app, password: ***}"),
        ("yaml", "- DB_PASSWORD=hunter2", "- DB_PASSWORD=***"),
        ("yaml", "host: db.internal", "host: db.internal"),
        # TOML
        ("toml", 'password = "hunter2"', 'password = "***"'),
        ("toml", 'db.password = "hunter2" # old', 'db.password = "***"'),
        ("toml", 'db = {id = 1, password = "hunter2"}', 'db = {id = 1, password = "***"}'),
        ("toml", '    "tokenizers>=0.20",', '    "tokenizers>=0.20",'),
        ("toml", '    "tokenizers==0.20",', '    "tokenizers==0.20",'),
        ("toml", 'tokenizers = "^0.20.1"', 'tokenizers = "^0.20.1"'),
        # dotenv
        ("dotenv", "API_KEY=hunter2", "API_KEY=***"),
        ("dotenv", 'export SECRET_KEY_BASE="hunter2"', 'export SECRET_KEY_BASE="***"'),
        ("dotenv", "# AUTH_KEY=hunter2", "# AUTH_KEY=***"),
        ("dotenv", "API_KEY= # ask the team", "API_KEY= # ask the team"),
        ("dotenv", "PORT=3000", "PORT=3000"),
        # Dockerfile
        ("dockerfile", "ENV API_TOKEN hunter2", "ENV API_TOKEN ***"),
        ("dockerfile", 'ENV PORT=80 API_TOKEN="hunter2"', 'ENV PORT=80 API_TOKEN="***"'),
        ("dockerfile", "ARG NPM_TOKEN=hunter2", "ARG NPM_TOKEN=***"),
        ("dockerfile", "RUN bundle install", "RUN bundle install"),
        # JSON
        ("json", '{"password": "hunter2", "b": 1}', '{"password": "***", "b": 1}'),
        ("json", '{"start": "API_TOKEN=hunter2 node ."}', '{"start": "API_TOKEN=*** node ."}'),
        ("json", '{"jsonwebtoken": "^9.0.2"}', '{"jsonwebtoken": "^9.0.2"}'),
        ("json", '{"secret": true, "token": ""}', '{"secret": true, "token": ""}'),
    ],
)
def test_masks_single_lines(language: str, source: str, expected: str) -> None:
    assert mask_config_secrets(source, language) == expected


@pytest.mark.parametrize(
    "value",
    [
        "${DB_PASSWORD}",
        "$DB_PASSWORD",
        '<%= ENV["DB_PASSWORD"] %>',
        "<%= ENV.fetch('DB_PASSWORD') %>",
        "true",
        "null",
        "",
    ],
)
def test_keeps_references_and_literals(value: str) -> None:
    for language, line in (("yaml", f"password: {value}"), ("dotenv", f"PASSWORD={value}")):
        assert mask_config_secrets(line, language) == line


@pytest.mark.parametrize(
    "value",
    [
        "${DB_PASSWORD:-hunter2}",
        '<%= ENV["DB_PASSWORD"] || "hunter2" %>',
        '<%= ENV.fetch("DB_PASSWORD", "hunter2") %>',
    ],
)
def test_masks_references_with_a_literal_fallback(value: str) -> None:
    assert mask_config_secrets(f"password: {value}", "yaml") == "password: ***"


def test_docker_assignment_keeps_quoted_reference() -> None:
    line = 'RUN sh -c "TOKEN=${TOKEN}"'
    assert mask_config_secrets(line, "dockerfile") == line


@pytest.mark.parametrize("language", ["yaml", "json", "toml", "text", "dotenv", "dockerfile"])
@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("postgres://app:hunter2@db/app", "postgres://app:***@db/app"),
        ("postgres://app:p@hunter2@db/app", "postgres://app:***@db/app"),
        ("redis://:hunter2@cache:6379/0", "redis://:***@cache:6379/0"),
        ("https://hunter2@pypi.example.com/simple", "https://***@pypi.example.com/simple"),
        ("git+ssh://git@github.com/org/lib.git", "git+ssh://git@github.com/org/lib.git"),
        ("http://localhost:3000/@scope/pkg", "http://localhost:3000/@scope/pkg"),
        ("postgres://app:${DB_PASS}@db/app", "postgres://app:${DB_PASS}@db/app"),
        ("postgres://app:${DB_PASS:-hunter2}@db", "postgres://app:***@db"),
    ],
)
def test_masks_url_logins_in_every_format(language: str, source: str, expected: str) -> None:
    assert mask_config_secrets(source, language) == expected


def test_yaml_masks_nested_list_and_block_values() -> None:
    source = """\
production:
  adapter: postgresql
  secrets: # rotated
    first: hunter2
# a comment does not end the block
    nested:
      - hunter2
      - name: hunter2
        other: hunter2
    from_env: <%= ENV["X"] %>
  pool: 5
  tokens:
  - hunter2
  private_key: |
    -----BEGIN KEY-----

    hunter2: hunter2
  certificate: public
  password: "hunter2
    hunter2"
  credentials: &defaults
    user: hunter2
  timeout: 30
"""
    expected = """\
production:
  adapter: postgresql
  secrets: # rotated
    first: ***
# a comment does not end the block
    nested:
      - ***
      - name: ***
        other: ***
    from_env: <%= ENV["X"] %>
  pool: 5
  tokens:
  - ***
  private_key: |
    ***

    ***
  certificate: public
  password: "***"
    ***
  credentials: &defaults
    user: ***
  timeout: 30
"""
    assert mask_config_secrets(source, "yaml") == expected


def test_toml_masks_sections_and_multiline_values() -> None:
    source = '''\
[tool.app]
name = "app"
secrets = [
  "hunter2",
  "hunter2]"
]
private_key = """
hunter2
"""
port = 80
[tool.app.credentials]
user = "hunter2"
[tool.other]
user = "visible"
'''
    masked = mask_config_secrets(source, "toml")

    assert "hunter2" not in masked
    assert masked.count("\n") == source.count("\n")
    assert 'name = "app"' in masked
    assert "port = 80" in masked
    assert 'user = "visible"' in masked


def test_dotenv_masks_multiline_quoted_value() -> None:
    source = 'PRIVATE_KEY="-----BEGIN\nhunter2\nEND"\nPORT=80\n'
    assert mask_config_secrets(source, "dotenv") == 'PRIVATE_KEY="***\n***\n***"\nPORT=80\n'


def test_json_masks_nested_values_and_stays_valid() -> None:
    source = """\
{
  "name": "app",
  "credentials": {
    "user": "hunter2",
    "ports": [8080, "hunter2"]
  },
  "paths": {"@/*": ["./src/*"]},
  "token": 12345,
  "version": "1.0.0"
}
"""
    masked = mask_config_secrets(source, "json")

    assert masked.count("\n") == source.count("\n")
    assert json.loads(masked) == {
        "name": "app",
        "credentials": {"user": "***", "ports": ["***", "***"]},
        "paths": {"@/*": ["./src/*"]},
        "token": "***",
        "version": "1.0.0",
    }


def test_json_comments_do_not_break_masking() -> None:
    source = '{\n  // don\'t "quote\n  /* a\n b */ "secret": "hunter2", // end\n  "a": "b"\n}'
    masked = mask_config_secrets(source, "json")
    assert masked == source.replace("hunter2", "***")


@pytest.mark.parametrize("language", ["yaml", "json", "toml", "text", "dotenv", "dockerfile"])
@pytest.mark.parametrize(
    "unit", ["a", " ", "&", "a:", "a=", "{a", '"', "<%", "${", "a://b:", "- ", "1."]
)
def test_long_lines_finish_quickly(language: str, unit: str) -> None:
    text = f"password: {unit * (50_000 // len(unit))}!"

    started = time.perf_counter()
    mask_config_secrets(text, language)
    mask_config_secrets(text.removeprefix("password: "), language)

    assert time.perf_counter() - started < 5
