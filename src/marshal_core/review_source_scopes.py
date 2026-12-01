"""Find complete callable scopes in pinned Python and JavaScript/TypeScript source."""

import ast
from collections import Counter
from pathlib import PurePosixPath
import re

_JS_CALLABLES = {
    "arrow_function", "function_declaration", "function_expression", "generator_function",
    "generator_function_declaration", "method_definition",
}


def callable_source_spans(path, text):
    """Return inclusive source line ranges, leaving unsupported grammar to the normal excerpt."""
    suffix = PurePosixPath(path).suffix.lower()
    if suffix == ".py":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return []
        return [
            (min((node.lineno, *(item.lineno for item in node.decorator_list))), node.end_lineno)
            for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.end_lineno is not None
        ]
    if suffix not in {".js", ".jsx", ".cjs", ".mjs", ".ts", ".tsx", ".cts", ".mts"}:
        return []
    from marshal_core.review_js_dependencies import _tree

    try:
        tree = _tree(path.removesuffix(".cts") + ".ts" if suffix == ".cts" else path, text)
    except ValueError:
        return []
    spans = []
    pending = [tree]
    while pending:
        node = pending.pop()
        pending.extend(node.named_children)
        if node.type not in _JS_CALLABLES:
            continue
        parent = node.parent
        if parent is not None and parent.type == "variable_declarator":
            node = parent
        end = node.end_point.row + int(node.end_point.column != 0)
        spans.append((node.start_point.row + 1, end))
    return spans


def enclosing_callable(spans, line):
    return min(((start, end) for start, end in spans if start <= line <= end),
               key=lambda span: span[1] - span[0], default=None)


def python_local_caller_spans(text, line, description, *, max_callers=4):
    """Find same-file lexical call sites, without inferring an attribute's receiver type."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    functions = [
        node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.end_lineno is not None
    ]
    names = Counter(node.name for node in functions)
    explicit = set(re.findall(r"[A-Za-z_]\w*", description))
    close = [node for node in functions if node.lineno - 2 <= line <= node.end_lineno + 2]
    close.sort(key=lambda node: (
        not node.lineno <= line <= node.end_lineno, node.end_lineno - node.lineno,
    ))
    prioritized = []
    if close and names[close[0].name] == 1:
        prioritized.append(close[0].name)
    prioritized.extend(node.name for node in functions if names[node.name] == 1
                       and node.name in explicit and node.name not in prioritized)
    rank = {name: index for index, name in enumerate(prioritized[:8])}
    if not rank:
        return []
    results = []
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        callee = call.func
        name = callee.id if isinstance(callee, ast.Name) else callee.attr if isinstance(callee, ast.Attribute) else None
        if name in rank:
            results.append((rank[name], call.lineno, name))
    return [(name, where) for _, where, name in sorted(set(results))[:max_callers]]
