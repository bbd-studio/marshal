"""Locate a selector close and subsequent poll path in Python source."""

import ast
from collections import Counter
from pathlib import PurePosixPath

from marshal_core.review_call_context import _bindings, _params, _qualified
from marshal_core.review_import_context import _module
from marshal_core.review_python_boundaries import _defined_names, _nodes


def _self_path(node):
    names = []
    while isinstance(node, ast.Attribute):
        names.append(node.attr)
        node = node.value
    return tuple(reversed(names)) if isinstance(node, ast.Name) and node.id == "self" else ()


def _factories(owner, aliases):
    for node in owner.body:
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        if not isinstance(node.value, ast.Call) or _qualified(node.value.func, aliases) != "attrs.field":
            continue
        if any(kw.arg == "factory" and _qualified(kw.value, aliases) == "selectors.DefaultSelector"
               for kw in node.value.keywords):
            yield node.target.id, node.lineno


def _methods_calling(owner, field):
    calls = {}
    for method in owner.body:
        if not isinstance(method, ast.FunctionDef):
            continue
        for node in _nodes(method.body):
            if isinstance(node, ast.Call) and (path := _self_path(node.func)) in ((field, "close"), (field, "select")):
                calls.setdefault(path[-1], (method, node.lineno))
    return calls


def _break_after(body, call):
    for left, right in zip(body, body[1:]):
        if isinstance(left, ast.Expr) and left.value is call and isinstance(right, ast.Break):
            return True
    return any(isinstance(node, ast.If) and (_break_after(node.body, call) or _break_after(node.orelse, call))
               for node in body)


def _loop_paths(owner, close_name, select_name):
    for method in owner.body:
        if not isinstance(method, ast.FunctionDef):
            continue
        for loop in _nodes(method.body):
            if not isinstance(loop, ast.While):
                continue
            calls = {name: node for node in _nodes(loop.body) if isinstance(node, ast.Call)
                     and len(path := _self_path(node.func)) == 1 and (name := path[0]) in {close_name, select_name}}
            if close_name not in calls or select_name not in calls or _break_after(loop.body, calls[close_name]):
                continue
            if calls[select_name].lineno < calls[close_name].lineno:
                yield method, loop, calls


def _tuple_factories(tree):
    rebound = _defined_names([node for node in tree.body if not isinstance(node, ast.FunctionDef)])
    names = Counter(node.name for node in tree.body if isinstance(node, ast.FunctionDef))
    shapes = {}
    for factory in tree.body:
        if (not isinstance(factory, ast.FunctionDef) or factory.decorator_list or factory.name in rebound
                or names[factory.name] != 1):
            continue
        last = factory.body[-1]
        if not isinstance(last, ast.Return) or not isinstance(last.value, ast.Tuple):
            continue
        size = len(last.value.elts)
        nodes = list(_nodes(factory.body))
        if any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in nodes):
            continue
        returns = [node.value for node in nodes if isinstance(node, ast.Return)]
        if all(isinstance(value, ast.Tuple) and len(value.elts) == size
               and all(not isinstance(item, ast.Starred) for item in value.elts) for value in returns):
            expression = ast.unparse(last.value)
            if len(expression) <= 160:
                shapes[factory.name] = {"return_line": last.lineno, "tuple_size": size, "return_expression": expression}
    return shapes


def _registration_data(owner, field, factories):
    for method in owner.body:
        if not isinstance(method, ast.FunctionDef):
            continue
        bound = _params(method.args) | _defined_names(method.body)
        for call in _nodes(method.body):
            if not isinstance(call, ast.Call) or _self_path(call.func) != (field, "register"):
                continue
            data = next((kw.value for kw in call.keywords if kw.arg == "data"), None)
            if len(call.args) == 3 and not any(isinstance(arg, ast.Starred) for arg in call.args):
                data = call.args[2]
            if isinstance(data, ast.Call) and isinstance(data.func, ast.Name) and data.func.id not in bound:
                if shape := factories.get(data.func.id):
                    yield {"registration_line": call.lineno, "factory": data.func.id, **shape}


def _unpacked_data(method, field):
    writes = Counter(node.id for node in _nodes(method.body)
                     if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)))
    events = {node.targets[0].id for node in _nodes(method.body)
              if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
              and isinstance(node.value, ast.Call) and _self_path(node.value.func) == (field, "select")}
    for loop in _nodes(method.body):
        if (not isinstance(loop, ast.For) or not isinstance(loop.iter, ast.Name) or loop.iter.id not in events
                or writes[loop.iter.id] != 1
                or not isinstance(loop.target, ast.Tuple) or not loop.target.elts):
            continue
        key = loop.target.elts[0]
        if not isinstance(key, ast.Name) or key.id in _defined_names(loop.body):
            continue
        for node in _nodes(loop.body):
            if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Tuple)
                    and isinstance(node.value, ast.Attribute) and node.value.attr == "data"
                    and isinstance(node.value.value, ast.Name) and node.value.value.id == key.id):
                return {"line": node.lineno, "expression": ast.unparse(node)}
    return None


def selector_lifecycle_observations(locations, tracked, read):
    if any(PurePosixPath(path).name == "selectors.py" or path.endswith("selectors/__init__.py") for path in tracked):
        return []
    rows = []
    for path, index in locations.items():
        if not path.endswith(".py"):
            continue
        changed = {line for line, status in index.items() if status == "changed_line"}
        source = "".join(read("head", path))
        if not changed or "DefaultSelector" not in source:
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            continue
        module = _module("local", "head", path)
        if module is None and "/src/" in path:
            module = _module("local", "head", path.split("/src/", 1)[1])
        if module is None:
            continue
        aliases = _bindings(tree.body, module, {})
        factories = _tuple_factories(tree)
        classes = [item for item in tree.body if isinstance(item, ast.ClassDef)]
        for base in classes:
            owners = [base, *(cls for cls in classes if any(isinstance(ref, ast.Name) and ref.id == base.name
                                                            for ref in cls.bases))]
            for field, declaration in _factories(base, aliases):
                calls = _methods_calling(base, field)
                if calls.keys() != {"close", "select"}:
                    continue
                close, closed_line = calls["close"]
                select, polled_line = calls["select"]
                for owner in owners:
                    if owner is not base and any(
                        isinstance(node, ast.FunctionDef) and node.name in {close.name, select.name}
                        for node in owner.body
                    ):
                        continue
                    for method, loop, sites in _loop_paths(owner, close.name, select.name):
                        if all(changed.isdisjoint(range(item.lineno, item.end_lineno + 1))
                               for item in (method, close, select)):
                            continue
                        row = {
                            "path": path, "class": base.name, "field": field, "factory_line": declaration,
                            "close_line": closed_line, "poll_line": polled_line,
                            "cleanup_call_line": sites[close.name].lineno, "poll_call_line": sites[select.name].lineno,
                            "loop_condition": ast.unparse(loop.test),
                            "loop_method": f"{owner.name}.{method.name}",
                        }
                        if unpack := _unpacked_data(select, field):
                            registrations = list(_registration_data(base, field, factories))[:4]
                            if registrations:
                                row.update(unpacked_data=unpack, registration_data=registrations)
                        rows.append(row)
                        if len(rows) == 3:
                            return rows
    return rows
