"""Tool arguments: shared types, validation, and the JSON Schemas sent to providers."""

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, StringConstraints, ValidationError

from app.connectors.llm.base import ToolCall
from app.engine.agent.render import clip, safe_name

# What the JSON Schemas may contain. Every provider accepts these, and the rest is checked here.
SCHEMA_KEYWORDS = frozenset(
    {
        "additionalProperties",
        "description",
        "enum",
        "items",
        "maximum",
        "minimum",
        "properties",
        "required",
        "type",
    }
)


class ToolInputError(Exception):
    """The call cannot work as written. The message tells the model what to change."""


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


def as_list(value: object) -> object:
    return [value] if isinstance(value, str) else value


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Names = Annotated[list[Name], BeforeValidator(as_list)]
Confidence = Literal["high", "medium", "low"]


def read_call[ArgumentsT: BaseModel](call: ToolCall, arguments: type[ArgumentsT]) -> ArgumentsT:
    if call.error is not None:
        raise ToolInputError(call.error)
    try:
        return arguments.model_validate(_without_nulls(call.arguments))
    except ValidationError as error:
        raise ToolInputError(_explain(error, arguments)) from None


def _without_nulls(value: Any) -> Any:
    """Models often send null for an argument they mean to leave out."""
    if isinstance(value, Mapping):
        return {key: _without_nulls(item) for key, item in value.items() if item is not None}
    return [_without_nulls(item) for item in value] if isinstance(value, list) else value


def portable_schema(arguments: type[BaseModel]) -> dict[str, Any]:
    schema = arguments.model_json_schema()
    return _portable(schema, schema.get("$defs", {}))


def _portable(schema: Mapping[str, Any], definitions: Mapping[str, Any]) -> dict[str, Any]:
    if "$ref" in schema:
        # Nested objects are written out in place, because not every provider follows references.
        schema = {**definitions[schema["$ref"].rpartition("/")[2]], **schema}
    kept = {key: value for key, value in schema.items() if key in SCHEMA_KEYWORDS}
    if "properties" in kept:
        kept["properties"] = {
            name: _portable(item, definitions) for name, item in kept["properties"].items()
        }
    if "items" in kept:
        kept["items"] = _portable(kept["items"], definitions)
    return kept


def _explain(error: ValidationError, arguments: type[BaseModel]) -> str:
    known = _field_names(portable_schema(arguments))
    problems: dict[str, None] = {}
    for item in error.errors(include_url=False, include_input=False, include_context=False):
        # Optional arguments also report that the value is not None, which helps nobody.
        if item["type"] == "none_required":
            continue
        # The rest of a location is type names, or names the model made up.
        parts = [str(part) for part in item["loc"] if isinstance(part, int) or part in known]
        if item["type"] == "extra_forbidden":
            *_, extra = item["loc"]
            name = ".".join([*parts, clip(safe_name(extra), 50)] if extra not in known else parts)
            usable = "" if len(item["loc"]) > 1 else f"; use {', '.join(arguments.model_fields)}"
            problems[f"{name} is not an argument here{usable}"] = None
        else:
            message = item["msg"].removeprefix("Value error, ")
            problems[f"{'.'.join(parts)}: {message}" if parts else message] = None
    return "; ".join(list(problems)[:5])


def _field_names(schema: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for name, item in schema.get("properties", {}).items():
        names |= {name} | _field_names(item)
    return names | (_field_names(schema["items"]) if "items" in schema else set())
