"""Find numeric test-input hints in Python source without evaluating the code."""

import ast
from math import isfinite

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_NESTED_SCOPES = (
    *_FUNCTIONS,
    ast.ClassDef,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)
_NUMERIC_OPERATORS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def _parse(source, *, expression=False):
    try:
        return ast.parse(source, mode="eval" if expression else "exec")
    except SyntaxError as error:
        raise ValueError(f"invalid Python syntax at line {error.lineno}: {error.msg}") from error


def _function_body(tree: ast.Module, name: str) -> list[ast.stmt]:
    path = name.split(".")
    if any(not segment.isidentifier() for segment in path):
        raise ValueError("function name must be a dotted Python identifier")
    body = tree.body
    for index, segment in enumerate(path):
        kind = _FUNCTIONS if index == len(path) - 1 else (ast.ClassDef,)
        matches = [node for node in body if isinstance(node, kind) and node.name == segment]
        if len(matches) != 1:
            raise ValueError(f"expected exactly one definition for {name!r}")
        body = matches[0].body
    return body


def _number(node):
    sign = 1
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        sign = -1 if isinstance(node.op, ast.USub) else 1
        node = node.operand
    if not isinstance(node, ast.Constant) or type(node.value) not in (int, float):
        return None
    number = node.value
    return sign * number if type(number) is int or isfinite(number) else None


def _nodes(stmts):
    for node in stmts:
        if not isinstance(node, _NESTED_SCOPES):
            yield node
            yield from _nodes(ast.iter_child_nodes(node))


def _truthiness_terms(node):
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _truthiness_terms(value)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield from _truthiness_terms(node.operand)
    else:
        yield node


def python_numeric_boundaries(
    source: str, function: str, fields: dict[str, str]
) -> dict[str, list[int | float]]:
    """Return cutoff hints for explicit numeric value and sequence length bindings.

    Bindings are names, attribute paths, or len() of either. The function reads
    simple comparisons, truthiness guards, and constant indexing. The caller
    supplies the finite test domain and verifies the observed behavior.
    """
    if not isinstance(fields, dict) or not fields:
        raise ValueError("fields must be a non-empty map of input names to Python expressions")
    expressions, lengths = {}, {}
    for field, expression in fields.items():
        if not isinstance(field, str) or not field.strip() or not isinstance(expression, str):
            raise ValueError("field names and expressions must be non-empty strings")
        node = _parse(expression.strip(), expression=True).body
        target = node
        length_binding = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "len"
            and len(node.args) == 1
            and not node.keywords
        )
        if length_binding:
            target = node.args[0]
        root = target
        while isinstance(root, ast.Attribute):
            root = root.value
        if not isinstance(root, ast.Name):
            raise ValueError("field expressions must be names, attributes, or len() of those")
        expressions.setdefault(ast.unparse(node), []).append(field)
        if length_binding:
            lengths.setdefault(ast.unparse(target), []).append(field)

    found: dict[str, dict[int | float, None]] = {}

    def add(bindings, node, value):
        for field in bindings.get(ast.unparse(node), ()):
            found.setdefault(field, {})[value] = None

    def boundary(left, op, right):
        if isinstance(op, _NUMERIC_OPERATORS):
            if (value := _number(right)) is not None:
                add(expressions, left, value)
        if (
            isinstance(op, (ast.Is, ast.IsNot))
            and isinstance(right, ast.Constant)
            and right.value is None
        ):
            add(lengths, left, 0)

    for node in _nodes(_function_body(_parse(source), function)):
        if isinstance(node, ast.Compare):
            for left, op, right in zip([node.left, *node.comparators], node.ops, node.comparators):
                boundary(left, op, right)
                boundary(right, op, left)
        elif isinstance(node, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            for condition in _truthiness_terms(node.test):
                add(expressions, condition, 0)
                add(lengths, condition, 0)
        elif isinstance(node, ast.Subscript):
            index = _number(node.slice)
            if type(index) is int:
                add(lengths, node.value, index if index >= 0 else -index - 1)
    return {field: sorted(found[field]) for field in sorted(found)}
