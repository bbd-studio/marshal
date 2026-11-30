"""Report measured pandas label alignment at statically recognized update calls."""

import ast
import json


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_EXAMPLE = {
    "tested_pandas": ["2.3.3", "3.0.3"],
    "receiver": {"existing": [2.0, 4.0]},
    "incoming": {"existing": [3.0, 0.0], "new": [5.0, 9.0]},
    "after_update": {"existing": [3.0, 0.0]},
    "after_reindex_to_incoming_columns_and_fillna_zero": {"existing": [3.0, 0.0], "new": [0.0, 0.0]},
    "same_row_index": [0, 1],
    "update_returns_none": True,
}
_PREPARED_EXAMPLE = {
    "tested_pandas": _EXAMPLE["tested_pandas"],
    "receiver": {"existing": [2.0, 4.0]},
    "incoming": {"existing": [3.0, None], "new": [5.0, 9.0]},
    "same_row_index": [0, 1],
    "after_loc_initialization_to_zero": {"existing": [0.0, 0.0], "new": [0.0, 0.0]},
    "after_update": {"existing": [3.0, 0.0], "new": [5.0, 9.0]},
}


def _empty_receiver_guard(call, receiver, parents):
    child = call
    while parent := parents.get(child):
        if isinstance(parent, ast.If) and child in parent.orelse:
            test = parent.test
            terms = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or) else (test,)
            if any(isinstance(term, ast.Attribute) and term.attr == "empty"
                   and ast.unparse(term.value) == receiver for term in terms):
                return parent.lineno
        child = parent
    return None


def _label_initialization(call, receiver, incoming, parents):
    statement = parents.get(call)
    if not isinstance(statement, ast.Expr) or statement.value is not call:
        return None
    container = parents.get(statement)
    if container is None:
        return None
    for _, siblings in ast.iter_fields(container):
        if not isinstance(siblings, list) or statement not in siblings:
            continue
        position = siblings.index(statement)
        if position == 0:
            return None
        init = siblings[position - 1]
        if not isinstance(init, ast.Assign) or len(init.targets) != 1:
            return None
        if not isinstance(init.value, ast.Constant) or type(init.value.value) not in (int, float) or init.value.value != 0:
            return None
        target = init.targets[0]
        expected = f"{receiver}.loc[{incoming}.index, {incoming}.columns]"
        return init.lineno if isinstance(target, ast.Subscript) and ast.unparse(target) == expected else None
    return None


def pandas_update_observations(locations, read):
    """Match changed update calls with evidence tying both frames to pandas."""
    # Call resolution also uses review_api, which imports the guidance below.
    from marshal_core.review_call_context import _bindings, _qualified, _params
    from marshal_core.review_import_context import _module
    from marshal_core.review_python_boundaries import _defined_names, _nodes

    rows = []
    for path, index in locations.items():
        if not path.endswith(".py"):
            continue
        changed = {line for line, status in index.items() if status == "changed_line"}
        if not changed:
            continue
        source = "".join(read("head", path))
        if "pandas" not in source or ".update" not in source:
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            continue
        module = _module("local", "head", path)
        if module is None:
            continue
        aliases = _bindings(tree.body, module, {})
        scopes = [(node, node.name) for node in tree.body if isinstance(node, _FUNCTIONS)]
        scopes.extend((method, f"{cls.name}.{method.name}")
                      for cls in tree.body if isinstance(cls, ast.ClassDef)
                      for method in cls.body if isinstance(method, _FUNCTIONS))
        for scope, name in scopes:
            local = _defined_names(scope.body)
            arguments = _params(scope.args)
            parameters = {
                param.arg for param in (*scope.args.posonlyargs, *scope.args.args, *scope.args.kwonlyargs)
                if param.arg not in local and _qualified(param.annotation, aliases) == "pandas.DataFrame"
            }
            if not parameters:
                continue
            frames = set(parameters)
            nodes = list(_nodes(scope.body))
            parents = {child: parent for parent in [scope, *nodes] for child in ast.iter_child_nodes(parent)}
            for node in nodes:
                if not isinstance(node, ast.Assign):
                    continue
                value = node.value
                if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr in {
                    "copy", "reindex",
                }:
                    value = value.func.value
                if isinstance(value, ast.Name) and value.id in parameters:
                    frames.update(ast.unparse(target) for target in node.targets
                                  if isinstance(target, (ast.Attribute, ast.Subscript))
                                  or isinstance(target, ast.Name) and target.id not in arguments)
            for node in nodes:
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                if (node.func.attr == "update" and len(node.args) == 1 and not node.keywords
                        and isinstance(node.args[0], ast.Name) and node.args[0].id in parameters
                        and not changed.isdisjoint(range(node.lineno, node.end_lineno + 1))):
                    receiver = ast.unparse(node.func.value)
                    if receiver not in frames:
                        continue
                    row = {"path": path, "line": node.lineno, "receiver": receiver, "function": name}
                    if guard := _empty_receiver_guard(node, receiver, parents):
                        row["empty_receiver_guard_line"] = guard
                    if initialized := _label_initialization(node, receiver, node.args[0].id, parents):
                        row["label_initialization_line"] = initialized
                    rows.append(row)
                    if len(rows) == 3:
                        return rows
    return rows


def pandas_update_guidance(rows):
    guard = (
        "A listed empty-receiver guard places the update in its else branch. Check the initialization "
        "branch before including an empty receiver in a finding.\n"
        if any("empty_receiver_guard_line" in row for row in rows) else ""
    )
    prepared = [row for row in rows if "label_initialization_line" in row]
    guidance = (
        "Standalone pandas observations. Confirm the receiver is a DataFrame on the affected path and "
        "check whether the caller supplies new columns or only overlapping labels. Trace where this code "
        "reads or writes the data and what later reindexing or filling does to a missing result.\n"
        + guard
    )
    evidence = {"locations": rows, **(_EXAMPLE if len(prepared) < len(rows) else {})}
    if prepared:
        guidance += (
            "At a listed label initialization, a directly preceding .loc assignment sets the incoming "
            "row and column positions to zero. If it succeeds, count those columns as present at update. "
            "Missing incoming values keep the initialized zero at those positions. "
            "The prepared example uses existing rows.\n"
        )
        evidence["prepared_receiver_example"] = _PREPARED_EXAMPLE
    return guidance + json.dumps(evidence)


def pandas_update_callers(rows, find_callers, read):
    """Collect a pinned cross-file call for each statically recognized function."""
    from marshal_core.review_call_context import _bindings, _call_sites
    from marshal_core.review_import_context import _module

    found = []
    for row in rows:
        file, function = row["path"], row["function"]
        module = _module("local", "head", file)
        expected = f"{module.name}.{function}"
        for path in find_callers(function.rsplit(".", 1)[-1])[:12]:
            if path == file or (caller_module := _module("local", "head", path)) is None:
                continue
            source = read("head", path)
            try:
                tree = ast.parse("".join(source))
            except (SyntaxError, ValueError, RecursionError):
                continue
            call = next((node for api, node in _call_sites(tree.body, _bindings(tree.body, caller_module, {}))
                         if api == expected), None)
            if call is None:
                continue
            owner = max((node for node in ast.walk(tree)
                         if isinstance(node, _FUNCTIONS)
                         and node.lineno < call.lineno <= node.end_lineno),
                        key=lambda node: node.lineno, default=None)
            start = max(1, call.lineno - 8)
            found.append({"path": path, "line": start, "call_line": call.lineno,
                          "function": owner.name if owner is not None else None,
                          "source": "".join(source[start - 1:call.lineno + 6])[:1500]})
            break
    return found


def pandas_caller_guidance(rows):
    return (
        "Pinned head call sites for the DataFrame updates above. Use the data flow in the caller to "
        "distinguish incorrect input preparation from incorrect storage of a computed result.\n"
        + json.dumps(rows)
    )
