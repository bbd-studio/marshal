"""Locate changed Python functions that sort tuples containing object payloads."""

import ast
import json
from pathlib import PurePosixPath
import textwrap


def tuple_sort_guidance(rows):
    return (
        "Pinned Python tuple ordering observations. Check whether ordinary inputs can tie on all "
        "leading fields, whether the final field then needs ordering, and how any failure propagates. "
        "The source observations alone do not establish a defect.\n"
        + json.dumps(rows, ensure_ascii=False)
    )


def _call_on(node, receiver, method):
    return (isinstance(node, ast.Call) and not node.keywords
            and isinstance(node.func, ast.Attribute) and node.func.attr == method
            and isinstance(node.func.value, ast.Name) and node.func.value.id == receiver)


def _sort_shapes(function):
    body = function.body
    for declaration, loop, sorting in zip(body, body[1:], body[2:]):
        if not (isinstance(declaration, ast.Assign) and len(declaration.targets) == 1
                and isinstance(declaration.targets[0], ast.Name)
                and isinstance(declaration.value, ast.List) and not declaration.value.elts
                and isinstance(loop, ast.For) and isinstance(loop.target, ast.Name) and not loop.orelse
                and len(loop.body) == 1 and isinstance(loop.body[0], ast.Expr)
                and isinstance(sorting, ast.Expr)):
            continue
        container = declaration.targets[0].id
        append, sort = loop.body[0].value, sorting.value
        if not (_call_on(append, container, "append") and len(append.args) == 1
                and isinstance(append.args[0], ast.Tuple) and len(append.args[0].elts) > 1
                and _call_on(sort, container, "sort") and not sort.args):
            continue
        *keys, payload = append.args[0].elts
        if isinstance(payload, ast.Name) and payload.id == loop.target.id:
            yield declaration.lineno, sort.lineno, keys, payload, sort


def _observation(path, line, keys, payload, sort):
    return {
        "path": path,
        "line": line,
        "operation": ast.unparse(sort),
        "leading_fields": [ast.unparse(key) for key in keys],
        "final_field": payload.id,
    }


def tuple_sort_observations(excerpt):
    """Describe matching statements in one pinned function excerpt."""
    tree = ast.parse(textwrap.dedent(excerpt["source"]))
    if len(tree.body) != 1 or not isinstance(tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        return []
    return [
        _observation(excerpt["path"], excerpt["line"] + line - 1, keys, payload, sort)
        for _, line, keys, payload, sort in _sort_shapes(tree.body[0])
    ]


def changed_tuple_sorts(locations, read, *, deletion_anchors=None):
    """Return bounded observations where additions or deletions touch the sort flow."""
    rows = []
    for path, index in locations.items():
        if (not path.endswith(".py")
                or {"test", "tests"} & set(PurePosixPath(path).parts[:-1])):
            continue
        anchors = {line for line, status in index.items() if status == "changed_line"}
        if deletion_anchors is not None:
            anchors.update(deletion_anchors.get(path, ()))
        if not anchors:
            continue
        try:
            tree = ast.parse("".join(read("head", path)))
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for start, line, keys, payload, sort in _sort_shapes(function):
                    if not any(pos in anchors for pos in range(start, line + 1)):
                        continue
                    row = _observation(path, line, keys, payload, sort)
                    if len(row["leading_fields"]) <= 8 and all(len(key) <= 120 for key in row["leading_fields"]):
                        rows.append(row)
                    if len(rows) == 4:
                        return rows
        except (SyntaxError, ValueError, RecursionError):
            continue
    return rows
