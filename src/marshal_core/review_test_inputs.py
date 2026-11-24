"""Select deterministic inputs for existing functional tests."""

from collections.abc import Sequence
from copy import deepcopy
from fractions import Fraction
from itertools import combinations, product
import json
from math import prod
from typing import TypedDict


class TestInputPlan(TypedDict):
    cases: list[dict[str, object]]
    individual_values_covered: int
    pairs_covered: int
    candidate_combinations: int


class TestInputPair(TypedDict):
    reference: dict[str, object]
    candidate: dict[str, object]


class TestInputPairPlan(TypedDict):
    pairs: list[TestInputPair]
    candidate_contexts: int
    input_executions: int


def _value_key(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _case_rules(cases, value_indices, varying_fields, *, kind):
    if not isinstance(cases, Sequence) or isinstance(cases, (str, bytes, bytearray)):
        raise ValueError(f"{kind}s must be an array of field-to-value objects")
    rules = []
    for fields in cases:
        if not isinstance(fields, dict) or not fields:
            raise ValueError(f"each {kind} must be a non-empty field-to-value object")
        rule = []
        for field, value in fields.items():
            if field not in value_indices:
                raise ValueError(f"{kind} references unknown field {field!r}")
            try:
                index = value_indices[field][_value_key(value)]
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{kind} value is outside the domain for field {field!r}") from exc
            if field in varying_fields:
                rule.append((varying_fields[field], index))
        rules.append(rule)
    return rules


def _matches(row, rule) -> bool:
    return all(row[field] == index for field, index in rule)


def _feedback_priority_indices(claims, row, targets, label):
    if not isinstance(claims, list):
        raise ValueError(f"observation {label} must be an array of priority case indices")
    resolved = set()
    for index in claims:
        if type(index) is not int or not 0 <= index < len(targets):
            raise ValueError(f"{label} priority case index is outside the target list")
        if not _matches(row, targets[index]):
            raise ValueError(f"observed input does not match {label} priority case {index}")
        resolved.add(index)
    return resolved


def continue_priority_inputs(
    domain: dict[str, list[object]], *,
    priority_cases: Sequence[dict[str, object]],
    observations: Sequence[dict],
    limit: int = 1,
    max_combinations: int = 4096,
    exclude: Sequence[dict[str, object]] = (),
) -> dict:
    """Suggest untried inputs for targets that execution has not verified."""
    _validate_bounds(domain, limit, max_combinations)
    fields, indices = _index_domain(domain)
    if prod(map(len, fields.values())) > max_combinations:
        raise ValueError(f"test input domain exceeds max_combinations ({max_combinations})")
    axes = {field: index for index, field in enumerate(fields)}
    targets = _case_rules(priority_cases, indices, axes, kind="priority case")
    exclusions = _case_rules(exclude, indices, axes, kind="exclusion")
    if not isinstance(observations, (list, tuple)):
        raise ValueError("observations must be an array")
    verified = set()
    tried = {}
    for event in observations:
        if not isinstance(event, dict) or event.keys() not in (
            {"input", "verified"}, {"input", "verified", "retry"},
        ):
            raise ValueError("each observation requires input and verified fields, with optional retry")
        case, claims = event["input"], event["verified"]
        if not isinstance(case, dict) or case.keys() != fields.keys():
            raise ValueError("each observed input must contain every domain field")
        assignments, = _case_rules([case], indices, axes, kind="observed input")
        row = tuple(value for _, value in sorted(assignments))
        confirmed = _feedback_priority_indices(claims, row, targets, "verified")
        retries = _feedback_priority_indices(event.get("retry", []), row, targets, "retry")
        if confirmed & retries:
            raise ValueError("a priority case cannot be both verified and scheduled for retry")
        verified.update(confirmed)
        tried[row] = retries

    pending = set(range(len(targets))) - verified
    candidates = []
    if pending:
        for row in product(*(range(len(options)) for options in fields.values())):
            if _excluded(row, exclusions):
                continue
            covered = {index for index in pending if _matches(row, targets[index])}
            if row in tried:
                covered &= tried[row]
            if covered:
                repeated = sum(_matches(row, targets[index]) for index in verified)
                distance = sum(index != 0 for index in row)
                candidates.append((row, covered, repeated, distance))
    unavailable = pending - {index for _, covered, _, _ in candidates for index in covered}
    planned = []
    retries = []
    outstanding = pending.copy()
    for _ in range(limit):
        if not outstanding or not candidates:
            break
        winner = max(range(len(candidates)), key=lambda i: (
            len(candidates[i][1] & outstanding), candidates[i][0] not in tried,
            -candidates[i][2], -candidates[i][3],
        ))
        row, covered, _, _ = candidates.pop(winner)
        if not covered & outstanding:
            break
        inputs = {name: deepcopy(options[index])
                  for (name, options), index in zip(fields.items(), row, strict=True)}
        if row in tried:
            retries.append({"input": inputs, "priority_cases": sorted(covered & outstanding)})
        outstanding.difference_update(covered)
        planned.append(inputs)
    return {"cases": planned, "unverified_priority_cases": sorted(pending),
            "unavailable_priority_cases": sorted(unavailable), **({"retries": retries} if retries else {})}


def _excluded(row, rules) -> bool:
    return any(_matches(row, rule) for rule in rules)


def _field_groups(groups, known_fields, *, exactly_two=False):
    kind = "comparison pair" if exactly_two else "priority group"
    if not isinstance(groups, Sequence) or isinstance(groups, (str, bytes, bytearray)):
        raise ValueError(f"{kind}s must be an array of field arrays")
    seen = set()
    axes = []
    for group in groups:
        if (
            not isinstance(group, Sequence)
            or isinstance(group, (str, bytes, bytearray))
            or len(group) < 2
            or (exactly_two and len(group) != 2)
            or not all(isinstance(field, str) for field in group)
            or len(set(group)) != len(group)
        ):
            quantity = "exactly two" if exactly_two else "at least two"
            raise ValueError(f"each {kind} must contain {quantity} distinct field names")
        unknown = set(group) - known_fields
        if unknown:
            raise ValueError(f"{kind} references unknown fields {sorted(unknown)!r}")
        identity = frozenset(group)
        if identity in seen:
            raise ValueError(f"{kind}s must be distinct")
        seen.add(identity)
        axes.append(tuple(group))
    return axes


def _numeric_endpoints(varying):
    endpoints = {}
    for axis, values in enumerate(varying):
        if all(type(value) in (int, float) for value in values):
            low, high = min(values), max(values)
            endpoints[axis] = {i for i, value in enumerate(values) if value in (low, high)}
    return endpoints


def _numeric_boundaries(boundaries, values_by_field):
    if boundaries is None:
        return []
    if not isinstance(boundaries, dict):
        raise ValueError("numeric_boundaries must be a field-to-numbers object")
    comparisons = []
    for field, numbers in boundaries.items():
        if field not in values_by_field:
            raise ValueError(f"numeric boundary references unknown field {field!r}")
        if not isinstance(numbers, list) or not numbers:
            raise ValueError("each numeric boundary field must have a non-empty number list")
        if not any(type(value) in (int, float) for value in values_by_field[field]):
            raise ValueError(f"numeric boundary field {field!r} must contain numeric domain values")
        if any(type(number) not in (int, float) for number in numbers):
            raise ValueError("numeric boundary thresholds must be finite numbers")
        try:
            targets = dict.fromkeys(Fraction(str(number)) for number in numbers)
        except ValueError as error:
            raise ValueError("numeric boundary thresholds must be finite numbers") from error
        comparisons.extend((field, target) for target in targets)
    return comparisons


def _extend_integer_boundaries(values_by_field, value_indices, cutoffs, ranges, pairs):
    if ranges is None:
        return
    if not isinstance(ranges, dict):
        raise ValueError("integer_boundary_ranges must be a field-to-range object")
    requested = {}
    for field, cutoff in cutoffs:
        requested.setdefault(field, []).append(cutoff)
    # Read peer values before expanding any fields so generated values never
    # become anchors for a second expansion.
    for first, second in pairs:
        for field, peer in ((first, second), (second, first)):
            if field in ranges:
                anchors = [
                    Fraction(str(value))
                    for value in values_by_field[peer]
                    if type(value) in (int, float)
                ]
                if anchors:
                    requested.setdefault(field, []).extend(anchors)
    for field, bounds in ranges.items():
        if field not in requested:
            raise ValueError(
                f"integer boundary range for {field!r} requires a numeric cutoff or comparison peer"
            )
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or any(type(value) is not int for value in bounds)
            or bounds[0] > bounds[1]
        ):
            raise ValueError(
                "integer boundary ranges must be inclusive [minimum, maximum] integer pairs"
            )
        lower, upper = bounds
        values = values_by_field[field]
        if any(type(value) is not int or not lower <= value <= upper for value in values):
            raise ValueError(
                f"domain values for {field!r} must be integers within its boundary range"
            )
        neighbors = set()
        for cutoff in requested[field]:
            floor = cutoff.numerator // cutoff.denominator
            if cutoff.denominator == 1:
                neighbors.update((floor - 1, floor, floor + 1))
            else:
                neighbors.update((floor, floor + 1))
        indices = value_indices[field]
        for value in sorted(neighbors):
            key = _value_key(value)
            if lower <= value <= upper and key not in indices:
                indices[key] = len(values)
                values.append(value)


def _comparison_points(rows, pairs, field_indices, values_by_field):
    if not pairs:
        return {}
    numeric_values = {
        field: [
            Fraction(str(value)) if type(value) in (int, float) else None
            for value in values_by_field[field]
        ]
        for field in {part for pair in pairs for part in pair if isinstance(part, str)}
    }

    def number(row, field):
        axis = field_indices.get(field)
        return numeric_values[field][row[axis] if axis is not None else 0]

    minima = {}
    distances_by_row = {}
    for row in rows:
        distances = {}
        for index, (left, right) in enumerate(pairs):
            a = number(row, left)
            b = number(row, right) if isinstance(right, str) else right
            if a is None or b is None:
                continue
            difference = a - b
            point = index, (difference > 0) - (difference < 0)
            distance = abs(difference)
            distances[point] = distance
            minima[point] = min(minima.get(point, distance), distance)
        distances_by_row[row] = distances
    return {
        row: (
            {point for point, distance in distances.items() if distance == minima[point]},
            set(distances),
        )
        for row, distances in distances_by_row.items()
    }


def _validate_bounds(domain, limit, max_combinations):
    if not isinstance(domain, dict) or not domain:
        raise ValueError("test input domain must be a non-empty JSON object")
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    if type(max_combinations) is not int or max_combinations < 1:
        raise ValueError("max_combinations must be a positive integer")


def _index_domain(domain):
    values_by_field = {}
    value_indices = {}
    for field, values in domain.items():
        if not isinstance(field, str) or not field or not isinstance(values, list) or not values:
            raise ValueError("each test input field must have a non-empty name and value list")
        unique = {}
        for value in values:
            try:
                key = _value_key(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid JSON test value for field {field!r}") from exc
            unique.setdefault(key, value)
        values_by_field[field] = list(unique.values())
        value_indices[field] = {key: index for index, key in enumerate(unique)}
    return values_by_field, value_indices


def _isolation_points(targets, value_indices, field_indices):
    if targets is None:
        return []
    if not isinstance(targets, dict):
        raise ValueError("isolate_values must be a field-to-values object")
    points = []
    for field, values in targets.items():
        if field not in value_indices:
            raise ValueError(f"isolate_values references unknown context field {field!r}")
        if not isinstance(values, list) or not values:
            raise ValueError("each isolate_values field must have a non-empty value list")
        try:
            positions = [value_indices[field][_value_key(value)] for value in values]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"isolate_values target is outside the domain for field {field!r}"
            ) from exc
        if field in field_indices:
            points.extend((field_indices[field], position) for position in positions)
    return list(dict.fromkeys(points))


def plan_test_inputs(
    domain: dict[str, list[object]],
    *,
    limit: int = 6,
    max_combinations: int = 4096,
    isolate_nulls: bool = False,
    isolate_values: dict[str, list[object]] | None = None,
    exclude: Sequence[dict[str, object]] = (),
    priority_cases: Sequence[dict[str, object]] = (),
    pack_priority_cases: bool = False,
    priority_groups: Sequence[Sequence[str]] = (),
    comparison_pairs: Sequence[Sequence[str]] = (),
    numeric_boundaries: dict[str, list[int | float]] | None = None,
    integer_boundary_ranges: dict[str, list[int]] | None = None,
) -> TestInputPlan:
    """Cover unseen field values, then unseen pairs, from an ordered finite JSON domain.

    When isolate_values is set, try each target with peers from the first eligible combination.
    When isolate_nulls is set, give declared null variants priority over the other variants.
    Each exclusion removes combinations matching all of its field values.
    Priority cases try declared value combinations before single-field variants.
    Packed priority cases favor rows covering the most outstanding cases at once.
    Priority groups give extra weight to numeric endpoints and then to untested group combinations.
    Comparison pairs favor the nearest eligible numeric values in each ordering.
    Numeric boundaries apply that rule to a field and a fixed cutoff.
    Integer boundary ranges permit new values next to fixed cutoffs or original peer values.
    The field and value order breaks ties. The function only selects data for the caller's tests.
    """
    _validate_bounds(domain, limit, max_combinations)
    values_by_field, value_indices = _index_domain(domain)
    cutoffs = _numeric_boundaries(numeric_boundaries, values_by_field)
    comparisons = _field_groups(comparison_pairs, domain.keys(), exactly_two=True)
    _extend_integer_boundaries(
        values_by_field, value_indices, cutoffs, integer_boundary_ranges, comparisons
    )

    combinations_count = prod(map(len, values_by_field.values()))
    if combinations_count > max_combinations:
        raise ValueError(f"test input domain exceeds max_combinations ({max_combinations})")

    varying_fields = [field for field, values in values_by_field.items() if len(values) > 1]
    varying = [values_by_field[field] for field in varying_fields]
    constant_count = len(domain) - len(varying)
    field_pairs = list(combinations(range(len(varying)), 2))
    field_indices = {field: index for index, field in enumerate(varying_fields)}
    isolation = _isolation_points(isolate_values, value_indices, field_indices)
    rules = _case_rules(exclude, value_indices, field_indices, kind="exclusion")
    targets = _case_rules(priority_cases, value_indices, field_indices, kind="priority case")
    priority_axes = [
        tuple(field_indices[field] for field in group if field in field_indices)
        for group in _field_groups(priority_groups, domain.keys())
    ]
    comparisons += cutoffs
    endpoints = _numeric_endpoints(varying) if priority_axes else {}
    remaining = [
        row
        for row in product(*(range(len(values)) for values in varying))
        if not _excluded(row, rules)
    ]
    combinations_count = len(remaining)
    if not remaining:
        raise ValueError("exclusions leave no test input combinations")
    comparison_points = _comparison_points(remaining, comparisons, field_indices, values_by_field)
    seen_values = set()
    seen_pairs = set()
    seen_priorities = set()
    seen_near = set()
    seen_comparisons = set()
    selected = []

    def points(row):
        return ((left, row[left], right, row[right]) for left, right in field_pairs)

    def priorities(row):
        return (
            (index, tuple(row[axis] for axis in group)) for index, group in enumerate(priority_axes)
        )

    boundary_axes = [tuple(axis for axis in group if axis in endpoints) for group in priority_axes]

    def score(row):
        near, relations = comparison_points.get(row, ((), ())) if selected else ((), ())
        new_priority = [item for item in priorities(row) if item not in seen_priorities]
        boundaries = sum(
            bool(boundary_axes[index])
            and all(row[axis] in endpoints[axis] for axis in boundary_axes[index])
            for index, _ in new_priority
        )
        return (
            sum(point not in seen_values for point in enumerate(row)),
            sum(point not in seen_near for point in near),
            sum(point not in seen_comparisons for point in relations),
            boundaries,
            len(new_priority),
            sum(pair not in seen_pairs for pair in points(row)),
        )

    def take(index):
        row = remaining.pop(index)
        seen_values.update(enumerate(row))
        seen_pairs.update(points(row))
        seen_priorities.update(priorities(row))
        near, relations = comparison_points.get(row, ((), ()))
        seen_near.update(near)
        seen_comparisons.update(relations)
        selected.append(row)

    budget = min(limit, combinations_count)
    take(max(range(len(remaining)), key=lambda i: score(remaining[i])))
    nominal = selected[0]
    if pack_priority_cases:
        pending = set(tuple(sorted(rule)) for rule in targets if not _matches(nominal, rule))

        def priority_score(index):
            row = remaining[index]
            return (sum(_matches(row, rule) for rule in pending),
                    -sum(a != b for a, b in zip(row, nominal)))

        while pending and len(selected) < budget:
            winner = max(range(len(remaining)), key=priority_score)
            covered = {rule for rule in pending if _matches(remaining[winner], rule)}
            if not covered:
                break
            take(winner)
            pending.difference_update(covered)
    else:
        for target in targets:
            if len(selected) == budget:
                break
            if any(_matches(row, target) for row in selected):
                continue
            closest = min(
                (i for i, row in enumerate(remaining) if _matches(row, target)),
                key=lambda i: sum(a != b for a, b in zip(remaining[i], nominal)),
                default=None,
            )
            if closest is not None:
                take(closest)
    focused = selected[1:]

    for axis, value in isolation:
        if len(selected) == budget:
            break
        variant = nominal[:axis] + (value,) + nominal[axis + 1 :]
        if variant in remaining:
            take(remaining.index(variant))

    for _ in range(budget - len(selected)):
        take(max(range(len(remaining)), key=lambda i: score(remaining[i])))

    if isolate_nulls:
        null_variants = [
            nominal[:field] + (index,) + nominal[field + 1 :]
            for field, values in enumerate(varying)
            for index, value in enumerate(values)
            if value is None and index != nominal[field]
        ]
        null_variants = [row for row in null_variants if not _excluded(row, rules)]
        selected = list(dict.fromkeys([nominal, *focused, *null_variants, *selected]))[:limit]
        seen_values = {point for row in selected for point in enumerate(row)}
        seen_pairs = {pair for row in selected for pair in points(row)}

    cases = []
    for row in selected:
        varying_values = iter(row)
        cases.append(
            {
                field: deepcopy(values[next(varying_values) if len(values) > 1 else 0])
                for field, values in values_by_field.items()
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


def plan_test_input_pairs(
    domain: dict[str, list[object]],
    *,
    field: str,
    reference: object,
    candidate: object,
    limit: int = 3,
    max_combinations: int = 4096,
    isolate_values: dict[str, list[object]] | None = None,
    priority_cases: Sequence[dict[str, object]] = (),
    pack_priority_cases: bool = False,
    numeric_boundaries: dict[str, list[int | float]] | None = None,
    comparison_pairs: Sequence[Sequence[str]] = (),
    integer_boundary_ranges: dict[str, list[int]] | None = None,
    exclude: Sequence[dict[str, object]] = (),
) -> TestInputPairPlan:
    """Select common contexts for two declared variants of one field."""
    if not isinstance(field, str):
        raise ValueError(f"variant references unknown field {field!r}")
    return plan_test_input_variants(
        domain,
        reference={field: reference},
        candidate={field: candidate},
        limit=limit,
        max_combinations=max_combinations,
        isolate_values=isolate_values,
        priority_cases=priority_cases,
        pack_priority_cases=pack_priority_cases,
        numeric_boundaries=numeric_boundaries,
        comparison_pairs=comparison_pairs,
        integer_boundary_ranges=integer_boundary_ranges,
        exclude=exclude,
    )


def plan_test_input_variants(
    domain: dict[str, list[object]],
    *,
    reference: dict[str, object],
    candidate: dict[str, object],
    allow_omission: bool = False,
    limit: int = 3,
    max_combinations: int = 4096,
    isolate_values: dict[str, list[object]] | None = None,
    priority_cases: Sequence[dict[str, object]] = (),
    pack_priority_cases: bool = False,
    numeric_boundaries: dict[str, list[int | float]] | None = None,
    comparison_pairs: Sequence[Sequence[str]] = (),
    integer_boundary_ranges: dict[str, list[int]] | None = None,
    exclude: Sequence[dict[str, object]] = (),
) -> TestInputPairPlan:
    """Select contexts for two variants, optionally omitting asymmetric fields."""
    _validate_bounds(domain, limit, max_combinations)
    values_by_field, value_indices = _index_domain(domain)
    if type(allow_omission) is not bool:
        raise ValueError("allow_omission must be a boolean")
    if not isinstance(reference, dict) or not isinstance(candidate, dict):
        raise ValueError("reference and candidate must be field-to-value objects")
    varied_fields = reference.keys() | candidate.keys()
    if not varied_fields or (not allow_omission and reference.keys() != candidate.keys()):
        raise ValueError("reference and candidate must define the same non-empty set of fields")

    fields = list(domain)
    indices = {field: position for position, field in enumerate(fields)}
    for field in varied_fields:
        if field not in indices:
            raise ValueError(f"variant references unknown field {field!r}")
    variants = []
    for values in (reference, candidate):
        fixed = dict.fromkeys(indices[field] for field in varied_fields)
        for field, value in values.items():
            try:
                fixed[indices[field]] = value_indices[field][_value_key(value)]
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"variant values are outside the domain for field {field!r}"
                ) from exc
        variants.append(fixed)
    left, right = variants
    if left == right:
        raise ValueError("reference and candidate variants must be distinct")

    contexts = {
        name: values for name, values in values_by_field.items() if name not in varied_fields
    }
    cutoffs = _numeric_boundaries(numeric_boundaries, contexts)
    comparisons = _field_groups(comparison_pairs, contexts.keys(), exactly_two=True)
    _extend_integer_boundaries(
        values_by_field, value_indices, cutoffs, integer_boundary_ranges, comparisons
    )
    rules = _case_rules(exclude, value_indices, indices, kind="exclusion")
    context_exclusions = []
    for rule in rules:
        fixed_conditions = [(position, index) for position, index in rule if position in left]
        if not any(
            all(variant[position] == index for position, index in fixed_conditions)
            for variant in variants
        ):
            continue
        projected = {
            fields[position]: values_by_field[fields[position]][index]
            for position, index in rule
            if position not in left
        }
        if not projected:
            raise ValueError("exclusions leave no shared context for the two variants")
        context_exclusions.append(projected)

    if contexts:
        plan = plan_test_inputs(
            contexts,
            limit=limit,
            max_combinations=max_combinations,
            isolate_values=isolate_values,
            priority_cases=priority_cases,
            pack_priority_cases=pack_priority_cases,
            numeric_boundaries=numeric_boundaries,
            comparison_pairs=comparisons,
            exclude=context_exclusions,
        )
        selected = plan["cases"]
        candidate_contexts = plan["candidate_combinations"]
    else:
        _isolation_points(isolate_values, {}, {})
        _case_rules(priority_cases, {}, {}, kind="priority case")
        selected, candidate_contexts = [{}], 1

    def with_variant(context, fixed):
        result = {}
        for position, name in enumerate(fields):
            if position in fixed:
                index = fixed[position]
                if index is None:
                    continue
                value = values_by_field[name][index]
            else:
                value = context[name]
            result[name] = deepcopy(value)
        return result

    pairs = [
        TestInputPair(reference=with_variant(context, left), candidate=with_variant(context, right))
        for context in selected
    ]
    return {
        "pairs": pairs,
        "candidate_contexts": candidate_contexts,
        "input_executions": 2 * len(pairs),
    }
