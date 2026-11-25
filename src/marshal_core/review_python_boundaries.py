"""Find test-input hints in Python source without evaluating the code."""

import ast
from itertools import combinations, islice, zip_longest
import json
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


def _find_definition(tree: ast.Module, name: str, final_kinds):
    path = name.split(".")
    if any(not segment.isidentifier() for segment in path):
        raise ValueError("function name must be a dotted Python identifier")
    body = tree.body
    for index, segment in enumerate(path):
        kind = final_kinds if index == len(path) - 1 else (ast.ClassDef,)
        matches = [node for node in body if isinstance(node, kind) and node.name == segment]
        if len(matches) != 1:
            raise ValueError(f"expected exactly one definition for {name!r}")
        target = matches[0]
        body = target.body
    return target


def _find_function(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    return _find_definition(tree, name, _FUNCTIONS)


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


def _truthiness_sites(node):
    if isinstance(node, (ast.If, ast.While, ast.IfExp, ast.Assert)):
        yield from _truthiness_terms(node.test)
    elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        # The last fallback is returned directly.
        for operand in node.values[:-1]:
            yield from _truthiness_terms(operand)


def _field_root(target, *, allow_zero_arg_calls=False, allow_recorded_calls=False):
    if (
        isinstance(target, ast.Call)
        and isinstance(target.func, ast.Name)
        and target.func.id == "getattr"
        and len(target.args) in (2, 3)
        and not target.keywords
        and isinstance(target.args[1], ast.Constant)
        and isinstance(target.args[1].value, str)
        and (len(target.args) == 2 or isinstance(target.args[2], ast.Constant)
             or (isinstance(target.args[2], ast.Dict) and not target.args[2].keys))
    ):
        target = target.args[0]
    if (
        isinstance(target, ast.Call)
        and isinstance(target.func, ast.Attribute)
        and target.func.attr in {"get", "pop"}
        and 1 <= len(target.args) <= 2
        and not target.keywords
        and all(isinstance(arg, ast.Constant) for arg in target.args)
        and isinstance(target.args[0].value, str)
    ):
        target = target.func.value
    while isinstance(target, (ast.Attribute, ast.Subscript)):
        if isinstance(target, ast.Subscript) and (
            not isinstance(target.slice, ast.Constant) or not isinstance(target.slice.value, str)
        ):
            return None
        target = target.value
    if (
        allow_zero_arg_calls and isinstance(target, ast.Call)
        and isinstance(target.func, ast.Name) and not target.args and not target.keywords
    ):
        return target.func
    if (
        allow_recorded_calls and isinstance(target, ast.Call)
        and isinstance(target.func, (ast.Name, ast.Attribute))
        and all(kw.arg is not None for kw in target.keywords)
        and all(isinstance(arg, ast.Constant) or _field_root(arg) is not None
                for arg in [*target.args, *(kw.value for kw in target.keywords)])
    ):
        return _field_root(target.func)
    return target if isinstance(target, ast.Name) else None


def _is_extrema_call(node):
    return (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in {"min", "max"} and len(node.args) >= 2 and not node.keywords
    )


def _binding_roots(node, *, allow_zero_arg_calls, allow_numeric_composites, allow_recorded_calls=False):
    root = _field_root(node, allow_zero_arg_calls=allow_zero_arg_calls, allow_recorded_calls=allow_recorded_calls)
    if root is not None:
        return {root.id}
    if not allow_numeric_composites:
        return None
    if _number(node) is not None:
        return set()
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
        terms = (node.left, node.right)
    elif _is_extrema_call(node):
        terms = node.args
    else:
        return None
    roots = set()
    for term in terms:
        child = _binding_roots(term, allow_zero_arg_calls=False, allow_numeric_composites=True)
        if child is None:
            return None
        roots.update(child)
    return roots


def _field_bindings(fields, *, allow_zero_arg_calls=False, allow_numeric_composites=False,
                    allow_recorded_calls=False):
    if not isinstance(fields, dict) or not fields:
        raise ValueError("fields must be a non-empty map of input names to Python expressions")
    expressions, lengths, roots = {}, {}, {}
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
        names = _binding_roots(target, allow_zero_arg_calls=allow_zero_arg_calls,
                               allow_numeric_composites=allow_numeric_composites,
                               allow_recorded_calls=allow_recorded_calls)
        if not names:
            raise ValueError(
                "field expressions must be names, attributes, literal-key lookups or subscripts, "
                "or len() of those"
            )
        expression_key = ast.unparse(node)
        expressions.setdefault(expression_key, []).append(field)
        roots[expression_key] = names
        if length_binding:
            lengths.setdefault(ast.unparse(target), []).append(field)
    return expressions, lengths, roots


def python_numeric_boundaries(
    source: str, function: str, fields: dict[str, str]
) -> dict[str, list[int | float]]:
    """Return cutoff hints for explicit numeric value and sequence length bindings.

    Bindings are names, attribute paths, literal-key lookups, or lengths of those.
    The function reads comparisons, truthiness guards, fallback operands, and indexing. The caller
    supplies the finite test domain and verifies the observed behavior.
    """
    expressions, lengths, _ = _field_bindings(fields)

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

    for node in _nodes(_find_function(_parse(source), function).body):
        if isinstance(node, ast.Compare):
            for left, op, right in zip([node.left, *node.comparators], node.ops, node.comparators):
                boundary(left, op, right)
                boundary(right, op, left)
        elif isinstance(node, ast.Subscript):
            index = _number(node.slice)
            if type(index) is int:
                add(lengths, node.value, index if index >= 0 else -index - 1)
        else:
            for condition in _truthiness_sites(node):
                add(expressions, condition, 0)
                add(lengths, condition, 0)
    return {field: sorted(found[field]) for field in sorted(found)}


def python_falsy_inputs(
    source: str, function: str, fields: dict[str, str], domain: dict[str, list[object]],
) -> dict[str, list[object]]:
    """Select declared falsy JSON inputs where Python tests a bound value's truthiness."""
    from marshal_core.review_test_inputs import _index_domain

    if not isinstance(domain, dict) or not domain:
        raise ValueError("test input domain must be a non-empty JSON object")
    values, _ = _index_domain(domain)
    expressions, lengths, _ = _field_bindings(fields)
    if unknown := fields.keys() - values.keys():
        raise ValueError(f"input bindings reference unknown fields {sorted(unknown)!r}")
    target = _find_function(_parse(source), function)
    selected = set()
    for node in _nodes(target.body):
        for term in _truthiness_sites(node):
            key = ast.unparse(term)
            selected.update(expressions.get(key, ()))
            selected.update(lengths.get(key, ()))
    result = {}
    for field, options in values.items():
        if field in selected and (hints := [value for value in options if not value]):
            result[field] = hints
    return result


def python_numeric_comparison_pairs(
    source: str, function: str, fields: dict[str, str], *, include_extrema: bool = False,
) -> list[list[str]]:
    """Find bound comparisons and optionally operands of bare min/max calls."""
    expressions, _, roots = _field_bindings(fields, allow_numeric_composites=include_extrema)
    module = _parse(source)
    target = _find_function(module, function)
    nodes = list(_nodes(target.body))
    args = target.args
    parameters = {arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    parameters.update(arg.arg for arg in (args.vararg, args.kwarg) if arg is not None)
    modified = {
        node.id
        for node in nodes
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
    }
    modified.update(
        node.name for node in nodes if isinstance(node, ast.ExceptHandler) and node.name
    )
    rerouted = parameters & modified
    shadowed = set()
    if include_extrema:
        shadowed = parameters | _defined_names(module.body) | _defined_names(target.body)

    pairs = set()
    for node in nodes:
        if isinstance(node, ast.Compare):
            operands = (
                (left, right)
                for left, op, right in zip([node.left, *node.comparators], node.ops, node.comparators)
                if isinstance(op, _NUMERIC_OPERATORS)
            )
        elif include_extrema and _is_extrema_call(node) and node.func.id not in shadowed:
            operands = combinations(node.args, 2)
        else:
            continue
        for left, right in operands:
            a, b = ast.unparse(left), ast.unparse(right)
            if a == b or (roots.get(a, set()) | roots.get(b, set())) & rerouted:
                continue
            for reference in expressions.get(a, ()):
                for candidate in expressions.get(b, ()):
                    pairs.add(tuple(sorted((reference, candidate))))
    return [list(pair) for pair in sorted(pairs)]


def _defined_names(body):
    names = {node.name for node in body if isinstance(node, (*_FUNCTIONS, ast.ClassDef))}
    for node in _nodes(body):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
    return names


def python_string_inputs(
    source: str, function: str, fields: dict[str, str]
) -> dict[str, list[str]]:
    """Find string literals compared to bound expressions, in first-seen order."""
    expressions, _, _ = _field_bindings(fields)
    found: dict[str, dict[str, None]] = {}

    def collect(target, candidates):
        names = expressions.get(ast.unparse(target), ())
        for candidate in candidates:
            if isinstance(candidate, ast.Constant) and isinstance(candidate.value, str):
                for name in names:
                    found.setdefault(name, {})[candidate.value] = None

    for node in _nodes(_find_function(_parse(source), function).body):
        if not isinstance(node, ast.Compare):
            continue
        for left, op, right in zip([node.left, *node.comparators], node.ops, node.comparators):
            if isinstance(op, (ast.Eq, ast.NotEq)):
                collect(left, (right,))
                collect(right, (left,))
            elif isinstance(op, (ast.In, ast.NotIn)) and isinstance(
                right, (ast.List, ast.Tuple, ast.Set)
            ):
                collect(left, right.elts)
    return {field: list(values) for field, values in found.items()}


def _literal_none(node):
    return isinstance(node, ast.Constant) and node.value is None


def _nullable_annotation(node):
    if _literal_none(node):
        return True
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            expression = _parse(node.value, expression=True).body
        except ValueError:
            return False
        return _nullable_annotation(expression)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _nullable_annotation(node.left) or _nullable_annotation(node.right)
    if isinstance(node, ast.Subscript):
        constructor = ast.unparse(node.value)
        if constructor in {"Optional", "typing.Optional"}:
            return True
        if constructor in {"Union", "typing.Union"} and isinstance(node.slice, ast.Tuple):
            return any(_nullable_annotation(part) for part in node.slice.elts)
    return False


def _nullable_default(node):
    if _literal_none(node):
        return True
    if not isinstance(node, ast.Call):
        return False
    constructor = ast.unparse(node.func)
    if constructor in {"Field", "pydantic.Field"} and node.args and _literal_none(node.args[0]):
        return True
    return constructor in {"Field", "pydantic.Field", "field", "dataclasses.field"} and any(
        item.arg == "default" and _literal_none(item.value) for item in node.keywords
    )


def _parameter_defaults(args):
    positional = (*args.posonlyargs, *args.args)
    return (
        *zip(positional[len(positional) - len(args.defaults) :], args.defaults),
        *zip(args.kwonlyargs, args.kw_defaults),
    )


def _keyword_scalar_defaults(function):
    positional_only = {arg.arg for arg in function.args.posonlyargs}
    defaults = {}
    for arg, value in _parameter_defaults(function.args):
        if arg.arg in positional_only:
            continue
        if isinstance(value, ast.Constant) and (
            value.value is None or type(value.value) in (str, bool)
        ):
            defaults[arg.arg] = value.value
        elif (number := _number(value)) is not None:
            defaults[arg.arg] = number
    return defaults


def python_default_variants(base_source: str, head_source: str, function: str) -> list[dict]:
    """Propose omission versus the explicit base default for changed keyword defaults."""
    base = _keyword_scalar_defaults(_find_function(_parse(base_source), function))
    head = _keyword_scalar_defaults(_find_function(_parse(head_source), function))
    return [
        {
            "parameter": name,
            "base_default": base[name],
            "head_default": value,
            "variants": {"reference": {}, "candidate": {name: base[name]}},
        }
        for name, value in head.items()
        if name in base and json.dumps(base[name]) != json.dumps(value)
    ]


def _declared_null_inputs(target):
    if isinstance(target, ast.ClassDef):
        for node in target.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if _nullable_annotation(node.annotation) or _nullable_default(node.value):
                    yield node.target.id
            elif isinstance(node, ast.Assign) and _nullable_default(node.value):
                yield from (left.id for left in node.targets if isinstance(left, ast.Name))
        return

    args = target.args
    positional = (*args.posonlyargs, *args.args)
    defaults = {arg.arg for arg, value in _parameter_defaults(args) if _nullable_default(value)}
    for arg in (*positional, *args.kwonlyargs):
        if arg.arg in defaults or _nullable_annotation(arg.annotation):
            yield arg.arg


def python_null_inputs(source: str, symbol: str, fields: dict[str, str]) -> dict[str, list[None]]:
    """Find explicit null comparisons and nullable parameter or class declarations."""
    expressions, _, _ = _field_bindings(fields)
    target = _find_definition(_parse(source), symbol, (*_FUNCTIONS, ast.ClassDef))
    found = set(_declared_null_inputs(target))
    if isinstance(target, _FUNCTIONS):
        for node in _nodes(target.body):
            if isinstance(node, ast.Compare):
                for left, op, right in zip(
                    [node.left, *node.comparators], node.ops, node.comparators
                ):
                    if not isinstance(op, (ast.Is, ast.IsNot)):
                        continue
                    if _literal_none(left):
                        found.add(ast.unparse(right))
                    if _literal_none(right):
                        found.add(ast.unparse(left))
    return {
        field: [None]
        for field in sorted({name for expr in found for name in expressions.get(expr, ())})
    }


def _mapping_null_lookups(node):
    if isinstance(node, ast.Compare):
        for key, op, owner in zip([node.left, *node.comparators], node.ops, node.comparators):
            if isinstance(op, (ast.In, ast.NotIn)):
                yield owner, key, None
    elif (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get" and len(node.args) == 2 and not node.keywords
    ):
        key, default = node.args
        if (
            isinstance(default, (ast.Dict, ast.List, ast.Tuple, ast.Set))
            or (isinstance(default, ast.Constant) and type(default.value) in (str, bool))
            or _number(default) is not None
        ):
            yield node.func.value, key, node


def python_mapping_null_inputs(
    source: str, function: str, fields: dict[str, str],
) -> dict[str, list[None]]:
    """Propose null for bound keys checked for presence or read with a non-null default."""
    expressions, _, _ = _field_bindings(fields)
    target = _find_function(_parse(source), function)
    found = set()
    for node in _nodes(target.body):
        for owner, key, lookup in _mapping_null_lookups(node):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                continue
            bound_key = ast.Subscript(value=owner, slice=key, ctx=ast.Load())
            getter = ast.Call(func=ast.Attribute(value=owner, attr="get", ctx=ast.Load()),
                              args=[key], keywords=[])
            for expression in (bound_key, getter, lookup):
                if expression is not None:
                    found.update(expressions.get(ast.unparse(expression), ()))
    return {name: [None] for name in sorted(found)}


def python_mapping_null_variants(
    source: str, function: str, fields: dict[str, str], domain: dict[str, list[object]],
    *, limit: int = 3, max_combinations: int = 4096,
) -> dict:
    """Plan omission and explicit null with the same remaining input fields."""
    from marshal_core.review_test_inputs import (
        _index_domain, _validate_bounds, plan_test_input_variants,
    )

    _validate_bounds(domain, limit, max_combinations)
    values, _ = _index_domain(domain)
    hints = python_mapping_null_inputs(source, function, fields)
    if unknown := fields.keys() - values.keys():
        raise ValueError(f"input bindings reference unknown fields {sorted(unknown)!r}")
    eligible = [field for field, options in values.items()
                if field in hints and any(value is None for value in options)]
    plans = []
    for field in eligible[:limit]:
        plan = plan_test_input_variants(
            values, reference={}, candidate={field: None}, allow_omission=True,
            limit=limit, max_combinations=max_combinations,
        )
        plans.append([{"field": field, **pair} for pair in plan["pairs"]])
    # Give each field one context before taking a second context for the same field.
    pairs = (pair for group in zip_longest(*plans) for pair in group if pair is not None)
    return {"eligible_fields": eligible, "pairs": list(islice(pairs, limit))}
