"""Detect changed finiteness checks that still read the pre-conversion input."""

import ast
import io
import json
import re
import tokenize


_IMPORT = re.compile(r"^import numpy(?: as (\w+))?\s*(?:#.*)?$")
_FUNCTION = re.compile(r"(?P<indent> *)\b(?:def|cpdef)\s+(?P<name>\w+)\(")
_CONVERSION = re.compile(
    r"(?P<indent> +)(?:(?:cdef )?(?P<type_alias>\w+)\.ndarray\s+)?"
    r"(?P<target>\w+)\s*=\s*(?P<alias>\w+)\.(?P<convert>asarray|ascontiguousarray)"
    r"\(\s*(?P<input>\w+)\s*,\s*dtype\s*=\s*(?P=alias)\.float64\s*\)\s*(?:#.*)?$"
)
_CHECK = re.compile(
    r"(?P<indent> +)if not (?P<alias>\w+)\.isfinite\((?P<input>\w+)\)\.all\(\):\s*(?:#.*)?$"
)
_MEASURED = {
    "shape": [1, 2],
    "numpy": "2.5.5",
    "pandas": "2.3.3",
    "finite_dataframe_all": "Series; scalar truth testing raises ValueError",
    "float_array_all": "scalar; true for finite inputs and false for NaN or infinity",
    "numeric_string_list": "float64 conversion succeeds; isfinite on the unconverted strings raises TypeError",
}


def _source_lines(source):
    lines = source.splitlines()
    # Cython code can be tokenized without parsing it as a Python AST.
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.STRING and token.start[0] < token.end[0]:
                for index in range(token.start[0] - 1, token.end[0]):
                    lines[index] = ""
    except (tokenize.TokenError, IndentationError):
        return []
    return lines


def _same_block(lines, owner, conversion, guard):
    guard_indent = len(guard["indent"])
    indent = len(conversion["indent"])
    if indent < guard_indent:
        return False
    if indent > guard_indent:
        for line in reversed(lines[owner:]):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if len(line) - len(line.lstrip()) < indent:
                return line.strip() == "cdef:" and len(line) - len(line.lstrip()) == guard_indent
        return False
    return True


def numpy_finiteness_observations(locations, read):
    """Find a recognized scalar truth check on input previously converted to float64."""
    observations = []
    for path, index in locations.items():
        if not path.endswith((".py", ".pyx")):
            continue
        changed = [line for line, status in index.items() if status == "changed_line"]
        if not changed:
            continue
        source = "".join(read("head", path))
        if "isfinite" not in source or "numpy" not in source:
            continue
        lines = _source_lines(source)
        aliases = {m[1] or "numpy" for line in lines if (m := _IMPORT.fullmatch(line))}
        for line in changed:
            if not 1 <= line <= len(lines) or not (guard := _CHECK.fullmatch(lines[line - 1])):
                continue
            alias, value = guard["alias"], guard["input"]
            if alias not in aliases:
                continue
            owner = next((i for i in range(line - 2, max(-1, line - 401), -1)
                          if _FUNCTION.match(lines[i])), None)
            if owner is None or len(_FUNCTION.match(lines[owner])["indent"]) >= len(guard["indent"]):
                continue
            alias_write = re.compile(rf"^\s*{re.escape(alias)}\s*=(?!=)")
            if any(alias_write.match(item) for item in lines[:line - 1]):
                continue
            for preceding in range(line - 2, owner, -1):
                conversion = _CONVERSION.fullmatch(lines[preceding])
                if (conversion is None or conversion["input"] != value or conversion["alias"] != alias
                        or conversion["type_alias"] not in {None, alias} or conversion["target"] == value
                        or not _same_block(lines[:preceding], owner, conversion, guard)):
                    continue
                target = conversion["target"]
                names = "|".join(map(re.escape, (value, target, alias)))
                reassignment = re.compile(
                    rf"^\s*(?:(?:cdef\s+)?\w+\.\w+\s+)?(?:{names})\s*=(?!=)"
                )
                intervening = lines[preceding + 1:line - 1]
                if any(reassignment.match(item) or (
                    item.strip() and not item.lstrip().startswith("#")
                    and len(item) - len(item.lstrip()) < len(guard["indent"])
                ) for item in intervening):
                    break
                observations.append({
                    "file": path, "line": line, "conversion_line": preceding + 1,
                    "function": _FUNCTION.match(lines[owner])["name"],
                    "guard_input": value, "float_array": target,
                })
                if len(observations) == 4:
                    return observations
                break
    return observations


def numpy_finiteness_guidance(rows):
    return (
        "Standalone NumPy and pandas behavior at a changed validation site. Check which object the "
        "guard actually receives after the displayed conversion. Verify finite and nonfinite inputs "
        "and the reported exception separately.\n" + json.dumps({"locations": rows, **_MEASURED})
    )


_MEMBERSHIP_MEASURED = {
    "operations": ["numpy.isin(series, [0, 1, nan]).all()", "numpy.isin(series.dropna(), [0, 1]).all()"],
    "duration_input": "Series with timedelta64[ns] values [1 day, 2 days, 3 days]",
    "numeric_input": "Series with values [0.0, 1.0, nan]",
    "runtimes": [
        {"numpy": "1.26.4", "pandas": "2.1.4", "duration": [False, "TypeError"], "numeric": [False, True]},
        {"numpy": "2.5.5", "pandas": "2.3.3", "duration": [False, False], "numeric": [False, True]},
    ],
}


def _membership_handles_type_error(call, parents):
    child = call
    while parent := parents.get(child):
        if isinstance(parent, (ast.Try, ast.TryStar)) and child in parent.body:
            for handler in parent.handlers:
                if isinstance(handler.type, ast.Name) and handler.type.id == "TypeError" and all(
                    isinstance(statement, ast.Pass) or (
                        isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Constant)
                        and statement.value.value is False
                    )
                    for statement in handler.body
                ):
                    return True
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            break
        child = parent
    return False


def numpy_membership_observations(locations, read):
    """Find typed array membership checks with a changed binary probe."""
    from marshal_core.review_call_context import _bindings, _call_sites
    from marshal_core.review_import_context import _module

    observations = []
    for path, index in locations.items():
        if not path.endswith(".py"):
            continue
        changed = {line for line, status in index.items() if status == "changed_line"}
        if not changed:
            continue
        source = "".join(read("head", path))
        if "isin" not in source or "dropna" not in source or "numpy" not in source:
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            continue
        module = _module("local", "head", path)
        if module is None:
            continue
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for qualified, call in _call_sites(tree.body, _bindings(tree.body, module, {})):
            if (qualified != "numpy.isin" or len(call.args) != 2 or call.keywords
                    or changed.isdisjoint(range(call.lineno, call.end_lineno + 1))):
                continue
            vector, entries = call.args
            if (not isinstance(vector, ast.Call) or not isinstance(vector.func, ast.Attribute)
                    or vector.func.attr != "dropna" or not isinstance(vector.func.value, ast.Name)
                    or vector.args or vector.keywords):
                continue
            if (not isinstance(entries, (ast.Tuple, ast.List)) or len(entries.elts) != 2
                    or any(not isinstance(node, ast.Constant) or type(node.value) is not int
                           or node.value != expected for expected, node in enumerate(entries.elts))):
                continue
            attr = parents.get(call)
            reduction = parents.get(attr)
            if (not isinstance(attr, ast.Attribute) or attr.attr != "all"
                    or not isinstance(reduction, ast.Call) or reduction.args or reduction.keywords
                    or _membership_handles_type_error(call, parents)):
                continue
            observations.append({
                "file": path, "line": call.lineno, "input": vector.func.value.id,
                "api": qualified, "expression": ast.unparse(call),
            })
            if len(observations) == 4:
                return observations
    return observations


def numpy_membership_guidance(rows):
    return (
        "Measured numpy.isin calls on ordinary pandas Series. dropna supplies the first argument. "
        "Check the dtype reaching this "
        "branch through a public caller and qualify the dependency combination in any finding. "
        "Numeric data with missing values are a separate case.\n"
        + json.dumps({"locations": rows, **_MEMBERSHIP_MEASURED})
    )
