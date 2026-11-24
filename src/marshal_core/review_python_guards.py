"""Suggest bounded input combinations for changes to Python branch guards."""

import ast
from collections import defaultdict
from itertools import product
from math import prod
import operator

from marshal_core.review_python_boundaries import (
    _field_bindings,
    _find_function,
    _nodes,
    _number,
    _parse,
)
from marshal_core.review_test_inputs import _index_domain, _validate_bounds, _value_key

_EQUALITY = {ast.Eq: operator.eq, ast.NotEq: operator.ne}
_IDENTITY = {ast.Is: operator.is_, ast.IsNot: operator.is_not}


def _guard_bodies(source, function):
    guards = defaultdict(list)
    for node in _nodes(_find_function(_parse(source), function).body):
        if isinstance(node, ast.If):
            guards[tuple(ast.dump(statement) for statement in node.body)].append(node.test)
    return guards


def _literal(node):
    return isinstance(node, ast.Constant) and (
        node.value is None or type(node.value) in (bool, str)
    )


def _operand(node, expressions):
    names = expressions.get(ast.unparse(node), ())
    if len(names) == 1:
        field = names[0]
        return {field}, operator.itemgetter(field)
    if _literal(node):
        return set(), lambda _: node.value
    if (number := _number(node)) is not None:
        return set(), lambda _: number
    return None


def _predicate(node, expressions):
    if isinstance(node, ast.BoolOp):
        predicates = [_predicate(value, expressions) for value in node.values]
        if any(predicate is None for predicate in predicates):
            return None
        fields, evaluate = zip(*predicates)
        combine = all if isinstance(node.op, ast.And) else any
        return set().union(*fields), lambda row: combine(test(row) for test in evaluate)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        child = _predicate(node.operand, expressions)
        if child is not None:
            fields, evaluate = child
            return fields, lambda row: not evaluate(row)
        return None
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, right = node.left, node.comparators[0]
        operation = type(node.ops[0])
        compare = _EQUALITY.get(operation)
        if compare is None and any(
            _literal(item) and type(item.value) is not str for item in (left, right)
        ):
            compare = _IDENTITY.get(operation)
        a, b = _operand(left, expressions), _operand(right, expressions)
        if compare is not None and a is not None and b is not None:
            return a[0] | b[0], lambda row: compare(a[1](row), b[1](row))
        return None
    return _operand(node, expressions)


def python_guard_inputs(
    base_source: str,
    head_source: str,
    function: str,
    fields: dict[str, str],
    domain: dict[str, list[object]],
    *,
    max_combinations: int = 4096,
) -> list[dict[str, object]]:
    """Select a nearby witness in each direction for matched if-guard changes."""
    _validate_bounds(domain, 1, max_combinations)
    values, _ = _index_domain(domain)
    if prod(map(len, values.values())) > max_combinations:
        raise ValueError(f"test input domain exceeds max_combinations ({max_combinations})")
    expressions, _, _ = _field_bindings(fields)
    if unknown := fields.keys() - domain.keys():
        raise ValueError(f"guard bindings reference unknown fields {sorted(unknown)!r}")

    base = _guard_bodies(base_source, function)
    head = _guard_bodies(head_source, function)
    targets = {}
    for body, after_nodes in head.items():
        before_nodes = base.get(body, ())
        if len(before_nodes) != 1 or len(after_nodes) != 1:
            continue
        before, after = before_nodes[0], after_nodes[0]
        if ast.dump(before) == ast.dump(after):
            continue
        a, b = _predicate(before, expressions), _predicate(after, expressions)
        if a is None or b is None:
            continue
        used = a[0] | b[0]
        selected = [field for field in values if field in used]
        if not selected:
            continue
        closest = {}
        for indices in product(*(range(len(values[field])) for field in selected)):
            row = {field: values[field][index] for field, index in zip(selected, indices)}
            left, right = bool(a[1](row)), bool(b[1](row))
            if left != right:
                distance = sum(index != 0 for index in indices)
                if (left, right) not in closest or distance < closest[left, right][0]:
                    closest[left, right] = distance, row
        for _, row in closest.values():
            targets.setdefault(_value_key(row), row)
    return list(targets.values())
