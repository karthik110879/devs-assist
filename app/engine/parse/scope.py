"""Find the names a function binds, so a local variable is not mistaken for a function."""

from tree_sitter import Node

from app.engine.parse.nodes import node_text

JS_FUNCTION_VALUES = {"arrow_function", "function_expression", "generator_function"}
JS_WRAPPERS = {"memo", "forwardRef"}
FUNCTION_NODES = JS_FUNCTION_VALUES | {
    # Python
    "function_definition",
    "lambda",
    # Ruby. Blocks are left out because they share the method's variables.
    "method",
    "singleton_method",
    # JavaScript and TypeScript
    "function_declaration",
    "generator_function_declaration",
    "method_definition",
}
# Node types that bind a name, with the field that holds it.
BINDING_FIELDS = {
    "assignment": "left",
    "operator_assignment": "left",
    "named_expression": "name",
    "for_statement": "left",
    "for_in_clause": "left",
    "for_in_statement": "left",
    "for": "pattern",
    "catch_clause": "parameter",
}
BINDING_NODES = {
    "as_pattern_target",
    "exception_variable",
    "block_parameters",
    "lambda_parameters",
}
NAME_NODES = {"identifier", "shorthand_property_identifier_pattern"}
NOT_BOUND = {
    "attribute",
    "call",
    "element_reference",
    "member_expression",
    "subscript",
    "subscript_expression",
    "type_annotation",
}


def bound_names(function: Node) -> frozenset[str]:
    """Return parameters and local variables. Local functions are not included."""
    names: set[str] = set()
    parameters = [
        child
        for field in ("parameters", "parameter")
        if (child := function.child_by_field_name(field)) is not None
    ]
    for parameter in parameters:
        names |= _pattern_names(parameter)
    pending = [child for child in function.named_children if child not in parameters]
    while pending:
        node = pending.pop()
        if node.type in FUNCTION_NODES:
            continue
        if node.type == "variable_declarator":
            if not binds_function(node):
                names |= _field_names(node, "name")
        elif node.type in BINDING_FIELDS:
            names |= _field_names(node, BINDING_FIELDS[node.type])
        elif node.type in BINDING_NODES:
            names |= _pattern_names(node)
        pending.extend(node.named_children)
    return frozenset(names)


def binds_function(node: Node) -> bool:
    value = node.child_by_field_name("value")
    while value is not None:
        if value.type in {"parenthesized_expression", "as_expression", "satisfies_expression"}:
            inner = [child for child in value.named_children if child.type != "type_identifier"]
            value = inner[0] if inner else None
        elif value.type == "call_expression" and _is_wrapper_call(value):
            arguments = value.child_by_field_name("arguments")
            value = None if arguments is None else next(iter(arguments.named_children), None)
        else:
            return value.type in JS_FUNCTION_VALUES
    return False


def _is_wrapper_call(node: Node) -> bool:
    callee = node.child_by_field_name("function")
    if callee is None:
        return False
    name = node_text(callee).strip()
    return name in JS_WRAPPERS or name.removeprefix("React.") in JS_WRAPPERS


def _field_names(node: Node, field: str) -> set[str]:
    child = node.child_by_field_name(field)
    return set() if child is None else _pattern_names(child)


def _pattern_names(node: Node) -> set[str]:
    if node.type in NAME_NODES:
        return {node_text(node)}
    if node.type in NOT_BOUND:
        return set()
    if node.type == "typed_parameter":
        return _pattern_names(node.named_children[0]) if node.named_children else set()
    # Read only the name side, so the default in `db=Depends(get_db)` stays visible.
    if node.type == "pair_pattern":
        return _field_names(node, "value")
    for field in ("pattern", "left", "name"):
        if node.child_by_field_name(field) is not None:
            return _field_names(node, field)
    names: set[str] = set()
    for child in node.named_children:
        names |= _pattern_names(child)
    return names
