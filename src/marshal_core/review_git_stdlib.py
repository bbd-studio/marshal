"""Attach bounded host-runtime observations for known pure standard-library calls."""

import ast
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tomllib

from marshal_core.review_call_context import _bindings, _call_sites
from marshal_core.review_git_stdlib_probes import _CASES, probe
from marshal_core.review_import_context import _module


_PROBED_TYPE_GUARDS = {"io.BytesIO", "http.client.HTTPResponse"}


def declared_python(tracked, read):
    path = "pyproject.toml"
    if path not in tracked:
        return None
    try:
        data = tomllib.loads("".join(read("head", path)))
    except (ValueError, RecursionError):
        return None
    project = data.get("project")
    value = project.get("requires-python") if isinstance(project, dict) else None
    return value if isinstance(value, str) and len(value) <= 200 else None


def _other_runtime(path, apis):
    script = Path(__file__).with_name("review_git_stdlib_probes.py")
    reply = subprocess.run([path, "-I", "-S", script, *apis], cwd=script.parent,
                           env={"PATH": os.defpath, "LANG": "C.UTF-8"},
                           capture_output=True, timeout=8, check=True)
    return json.loads(reply.stdout)


def _call_context(call, parents, changed):
    child = call
    handlers = []
    while parent := parents.get(child):
        if isinstance(parent, (ast.Try, ast.TryStar)) and child in parent.body:
            handlers.extend(ast.unparse(handler.type) if handler.type is not None else "bare except"
                            for handler in parent.handlers)
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            touched = not changed.isdisjoint(range(parent.lineno, parent.end_lineno + 1))
            return touched, {"function": parent.name, "local_handlers": handlers}
        child = parent
    return False, {}


def stdlib_observations(locations, tracked, read, interpreters=(), *, include_call_context=False):
    """Record observations at changed call sites with a statically resolved import."""
    modules = {api.split(".", 1)[0] for api in _CASES}
    shadowed = {module for module in modules if any(
        PurePosixPath(path).name == f"{module}.py"
        or path.endswith(f"/{module}/__init__.py")
        or path == f"{module}/__init__.py"
        for path in tracked
    )}
    rows = []
    seen = set()
    for path, index in locations.items():
        if not path.endswith(".py"):
            continue
        changed = {line for line, status in index.items() if status == "changed_line"}
        if not changed:
            continue
        try:
            tree = ast.parse("".join(read("head", path)))
        except (SyntaxError, ValueError, RecursionError):
            continue
        if any(isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
               for node in ast.walk(tree)):
            continue
        module = _module("local", "head", path)
        if module is None:
            continue
        aliases = _bindings(tree.body, module, {})
        parents = ({child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
                   if include_call_context else {})
        guards = _PROBED_TYPE_GUARDS if include_call_context else ()
        for api, call in _call_sites(tree.body, aliases, type_guards=guards):
            if api not in _CASES or api.split(".", 1)[0] in shadowed or api in seen:
                continue
            touched, context = _call_context(call, parents, changed)
            call_changed = not changed.isdisjoint(range(call.lineno, (call.end_lineno or call.lineno) + 1))
            if not call_changed and not touched:
                continue
            type_guard = isinstance(call.func, ast.Name) and call.func.id == "isinstance" and "isinstance" not in aliases
            if type_guard and not call_changed:
                continue
            seen.add(api)
            record = {"file": path, "line": call.lineno, "api": api}
            if type_guard:
                record["selection"] = "type_guard"
            if include_call_context:
                record.update(context, call_changed=call_changed)
            rows.append(record)
            if len(rows) == 4:
                break
        if len(rows) == 4:
            break
    if not rows:
        return []
    apis = [row["api"] for row in rows]
    runtimes = [probe(apis)]
    for interpreter in interpreters:
        try:
            measured = _other_runtime(interpreter, apis)
        except (subprocess.SubprocessError, OSError, ValueError):
            continue
        if measured["runtime"] not in {row["runtime"] for row in runtimes}:
            runtimes.append(measured)
    return [row | {"runtime": measurement["runtime"], "observations": measurement["results"][row["api"]]}
            for row in rows for measurement in runtimes]
