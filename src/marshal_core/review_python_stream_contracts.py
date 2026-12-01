"""Recognize changed Python iterator and borrowed-stream contracts from source."""

import ast
import json

from marshal_core.review_git_stdlib_probes import _text_wrapper_ownership
from marshal_core.review_python_boundaries import _defined_names, _nodes

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_OTHER_ERRORS = {"EOFError", "RuntimeError", "ValueError", "TypeError", "IndexError", "OSError"}


def _local_names(function):
    args = function.args
    parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
    return _defined_names(function.body) | {arg.arg for arg in parameters if arg is not None}


def _raised_name(node):
    value = node.exc
    if isinstance(value, ast.Call):
        value = value.func
    return value.id if isinstance(value, ast.Name) else None


def _iterator_exits(tree):
    globals_ = _defined_names(tree.body)
    for cls in (node for node in tree.body if isinstance(node, ast.ClassDef)):
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name != "__next__":
                continue
            for handler in _nodes(method.body):
                if (not isinstance(handler, ast.ExceptHandler) or not isinstance(handler.type, ast.Name)
                        or handler.type.id != "StopIteration" or not handler.body):
                    continue
                last = handler.body[-1]
                prior = handler.body[:-1]
                if (not isinstance(last, ast.Raise)
                        or not all(isinstance(stmt, (ast.Pass, ast.Expr, ast.Assign)) for stmt in prior)
                        or (name := _raised_name(last)) not in _OTHER_ERRORS):
                    continue
                if {"StopIteration", name} & (globals_ | _local_names(method)):
                    continue
                yield {"class": cls.name, "line": last.lineno, "caught": "StopIteration", "raised": name}


def _text_wrapper_names(tree):
    names = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            names.update(f"{alias.asname or alias.name}.TextIOWrapper" for alias in stmt.names if alias.name == "io")
        elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module == "io":
            names.update(alias.asname or alias.name for alias in stmt.names if alias.name == "TextIOWrapper")
    assigned = _defined_names([stmt for stmt in tree.body if not isinstance(stmt, (ast.Import, ast.ImportFrom))])
    return {name for name in names if name.split(".")[0] not in assigned}


def _plain_wrapper_subclass(cls, wrappers):
    if (cls.decorator_list or cls.keywords or len(cls.bases) != 1
            or ast.unparse(cls.bases[0]) not in wrappers):
        return False
    methods = {node.name: node for node in cls.body if isinstance(node, _FUNCTIONS)}
    if {"close", "detach", "__new__", "__del__", "__exit__"} & methods.keys():
        return False
    constructor = methods.get("__init__")
    if constructor is None:
        return True
    positional = [*constructor.args.posonlyargs, *constructor.args.args]
    if constructor.decorator_list or len(positional) < 2:
        return False
    parameter = positional[1].arg
    calls = [node for node in _nodes(constructor.body) if isinstance(node, ast.Call)
             and ast.unparse(node.func) == "super().__init__"]
    return len(calls) == 1 and bool(calls[0].args) and isinstance(calls[0].args[0], ast.Name) and (
        calls[0].args[0].id == parameter and parameter not in _defined_names(constructor.body)
    )


def _borrowed_buffers(tree):
    wrappers = _text_wrapper_names(tree)
    wrappers.update(cls.name for cls in tree.body
                    if isinstance(cls, ast.ClassDef) and _plain_wrapper_subclass(cls, wrappers))
    if not wrappers:
        return
    scopes = []
    for node in tree.body:
        if isinstance(node, _FUNCTIONS):
            scopes.append((node.name, node))
        elif isinstance(node, ast.ClassDef):
            scopes.extend((f"{node.name}.{method.name}", method) for method in node.body
                          if isinstance(method, _FUNCTIONS))
    for label, function in scopes:
        nodes = list(_nodes(function.body))
        if any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "detach"
               for node in nodes):
            continue
        names = _local_names(function)
        for node in nodes:
            if not isinstance(node, ast.Call) or not node.args:
                continue
            callee = ast.unparse(node.func)
            arg = node.args[0]
            if (callee in wrappers and callee.split(".")[0] not in names
                    and isinstance(arg, ast.Attribute) and arg.attr == "buffer"):
                yield {"function": label, "line": node.lineno, "wrapper": callee, "buffer": ast.unparse(arg)[:200]}


def python_stream_contract_observations(locations, read):
    facts = []
    for path, index in locations.items():
        if not path.endswith(".py"):
            continue
        try:
            base, head = [ast.parse("".join(read(side, path))) for side in ("base", "head")]
        except (SyntaxError, ValueError, RecursionError):
            continue
        for selector, kind in ((_iterator_exits, "iterator_exhaustion"), (_borrowed_buffers, "borrowed_buffer")):
            old = {tuple((k, v) for k, v in row.items() if k != "line") for row in selector(base)}
            for row in selector(head):
                fingerprint = tuple((k, v) for k, v in row.items() if k != "line")
                if index.get(row["line"]) == "changed_line" and fingerprint not in old:
                    facts.append({"file": path, "kind": kind, **row})
                    if len(facts) == 6:
                        return facts
    return facts


def python_stream_contract_guidance(rows):
    guidance = ["Pinned Python stream and iterator patterns from changed source. Trace a real caller and the base outcome."]
    kinds = {row["kind"] for row in rows}
    if "iterator_exhaustion" in kinds:
        guidance.append("When __next__ reclassifies StopIteration as the listed exception, ordinary iteration "
                        "raises that exception instead of terminating normally. Check stream iteration separately from prompt APIs.")
    if "borrowed_buffer" in kinds:
        measured = {action: _text_wrapper_ownership(action) for action in ("close", "detach")}
        guidance.append("Local TextIOWrapper over an existing text stream's buffer: "
                        + json.dumps(measured, separators=(",", ":"))
                        + ". Verify whether the original owner remains in use after the second wrapper exits, "
                          "and whether the actual path detaches the borrowed buffer.")
    return "\n".join((*guidance, json.dumps(rows, separators=(",", ":"), ensure_ascii=False)))
