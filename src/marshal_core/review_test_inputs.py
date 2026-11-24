"""Select deterministic inputs for existing functional tests."""

from copy import deepcopy
from itertools import combinations, product
import json
from math import prod
from typing import TypedDict


class TestInputPlan(TypedDict):
    cases: list[dict[str, object]]
    individual_values_covered: int
    pairs_covered: int
    candidate_combinations: int


def plan_test_inputs(
    domain: dict[str, list[object]],
    *,
    limit: int = 6,
    max_combinations: int = 4096,
    isolate_nulls: bool = False,
) -> TestInputPlan:
    """Cover unseen field values, then unseen pairs, from an ordered finite JSON domain.

    When isolate_nulls is set, try each declared null alongside the first values of the other fields.
    The field and value order breaks ties. The function only selects data for the caller's tests.
    """
    if not isinstance(domain, dict) or not domain:
        raise ValueError("test input domain must be a non-empty JSON object")
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    if type(max_combinations) is not int or max_combinations < 1:
        raise ValueError("max_combinations must be a positive integer")

    values_by_field = []
    for field, values in domain.items():
        if not isinstance(field, str) or not field or not isinstance(values, list) or not values:
            raise ValueError("each test input field must have a non-empty name and value list")
        unique = {}
        for value in values:
            try:
                key = json.dumps(value, sort_keys=True, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid JSON test value for field {field!r}") from exc
            unique.setdefault(key, value)
        values_by_field.append(list(unique.values()))

    combinations_count = prod(map(len, values_by_field))
    if combinations_count > max_combinations:
        raise ValueError(f"test input domain exceeds max_combinations ({max_combinations})")

    varying = [values for values in values_by_field if len(values) > 1]
    constant_count = len(domain) - len(varying)
    field_pairs = list(combinations(range(len(varying)), 2))
    remaining = list(product(*(range(len(values)) for values in varying)))
    seen_values = set()
    seen_pairs = set()
    selected = []

    def points(row):
        return ((left, row[left], right, row[right]) for left, right in field_pairs)

    def score(row):
        return (
            sum(point not in seen_values for point in enumerate(row)),
            sum(pair not in seen_pairs for pair in points(row)),
        )

    for _ in range(min(limit, combinations_count)):
        index = max(range(len(remaining)), key=lambda i: score(remaining[i]))
        row = remaining.pop(index)
        seen_values.update(enumerate(row))
        seen_pairs.update(points(row))
        selected.append(row)

    if isolate_nulls:
        nominal = selected[0]
        null_variants = [
            nominal[:field] + (index,) + nominal[field + 1 :]
            for field, values in enumerate(varying)
            for index, value in enumerate(values)
            if value is None and index != nominal[field]
        ]
        selected = list(dict.fromkeys([nominal, *null_variants, *selected]))[:limit]
        seen_values = {point for row in selected for point in enumerate(row)}
        seen_pairs = {pair for row in selected for pair in points(row)}

    cases = []
    for row in selected:
        varying_values = iter(row)
        cases.append(
            {
                field: deepcopy(values[next(varying_values) if len(values) > 1 else 0])
                for field, values in zip(domain, values_by_field, strict=True)
            }
        )

    # Pairs with a constant field add the same gain to rows tied on new individual values.
    constant_pairs = constant_count * len(seen_values) + constant_count * (constant_count - 1) // 2
    return {
        "cases": cases,
        "individual_values_covered": len(seen_values) + constant_count,
        "pairs_covered": len(seen_pairs) + constant_pairs,
        "candidate_combinations": combinations_count,
    }
