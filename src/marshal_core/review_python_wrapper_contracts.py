"""Follow changed None-aware wrappers to inherited truthiness-based rewrites."""

import ast
from functools import lru_cache
import json


def _is_none(node):
    return isinstance(node, ast.Constant) and node.value is None


def _wrapper(node):
    if not isinstance(node, ast.IfExp) or not _is_none(node.body):
        return None
    guard, call = node.test, node.orelse
    if (isinstance(guard, ast.Compare) and len(guard.ops) == 1 and isinstance(guard.ops[0], ast.Is)
            and _is_none(guard.comparators[0]) and isinstance(guard.left, ast.Name)
            and isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and not call.keywords
            and len(call.args) == 1 and isinstance(call.args[0], ast.Name) and call.args[0].id == guard.left.id):
        return call.func.id
    return None


def _rewrite(node, method):
    if (isinstance(node, ast.IfExp) and isinstance(node.test, ast.Name) and _is_none(node.orelse)
            and isinstance(node.body, ast.Call) and isinstance(node.body.func, ast.Attribute)
            and node.body.func.attr == method and isinstance(node.body.func.value, ast.Name)
            and node.body.func.value.id == node.test.id):
        return ast.unparse(node)
    return None


def _rewrite_nodes(body):
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        yield from _rewrite_nodes(ast.iter_child_nodes(node))


def python_wrapper_observations(locations, read):
    """Find inherited replacement that converts falsey children to None."""
    from marshal_core.review_call_context import _bindings
    from marshal_core.review_import_context import _module

    @lru_cache(maxsize=32)
    def parse(path):
        source = "".join(read("head", path))
        if not source:
            return None
        try:
            return ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            return None

    def inherited(path, name, visited, overridden):
        if (path, name) in visited or len(visited) == 5:
            return []
        visited = visited | {(path, name)}
        tree = parse(path)
        if tree is None:
            return []
        matching = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == name]
        if len(matching) == 1:
            cls = matching[0]
            methods = [node for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
            found = [
                {"file": path, "line": node.lineno, "method": f"{name}.{method.name}", "expression": expression}
                for method in methods if method.name not in overridden
                for node in _rewrite_nodes(method.body) if (expression := _rewrite(node, method.name))
            ]
            hidden = overridden | {node.name for node in methods}
            for base in cls.bases:
                if isinstance(base, ast.Name):
                    found.extend(inherited(path, base.id, visited, hidden))
            return found
        module = _module("local", "head", path)
        if matching or module is None:
            return []
        target = _bindings(tree.body, module, {}).get(name, "")
        parent, _, member = target.rpartition(".")
        if not parent:
            return []
        relative = parent.replace(".", "/") + ".py"
        paths = [relative, f"src/{relative}", f"python/{relative}"]
        matches = [file for file in paths if parse(file) is not None]
        return inherited(matches[0], member, visited, overridden) if len(matches) == 1 else []

    observations = []
    for file, index in locations.items():
        if not file.endswith(".py"):
            continue
        tree = parse(file)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if index.get(getattr(node, "lineno", 0)) != "changed_line":
                continue
            name = _wrapper(node)
            if name is None:
                continue
            found = inherited(file, name, set(), set())
            if found:
                observations.append({"file": file, "line": node.lineno, "constructs": name,
                                     "inherited_rewrites": found[:3]})
            if len(observations) == 3:
                return observations
    return observations


def python_wrapper_guidance(rows):
    return (
        "Pinned Python source path from a changed wrapper to an inherited expression rewrite. "
        "Check whether an existing child can have a false truth value, which caller invokes the "
        "rewrite and whether later code can consume a None child.\n"
        + json.dumps(rows, separators=(",", ":"))
    )
