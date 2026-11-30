"""Turn observed JSON values into patch-bound functional check evidence."""

from collections import Counter, defaultdict
from collections.abc import Sequence
from fractions import Fraction
from hashlib import sha256
import json
from math import isfinite
import operator
import re
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

from marshal_core.review_checks import (
    ApplicationOutcome,
    CheckComparison,
    CheckEvidence,
    CheckObservation,
    RaisedOutcome,
    ReturnedOutcome,
    TimedOutOutcome,
)


class ObservedValue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["observed"] = "observed"
    value: JsonValue


class UnavailableValue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    status: Literal["skipped", "error", "not_applicable"]
    evidence: str = Field(min_length=1)


ExceptionType = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ExceptionSpec(BaseModel):
    """An application exception and its optional explicit cause chain."""

    model_config = ConfigDict(extra="forbid", strict=True)

    exception_type: ExceptionType
    message: str | None = None
    cause_types: list[ExceptionType] | None = None


class RaisedValue(ExceptionSpec):
    """The tested operation ran and raised an exception."""

    status: Literal["raised"] = "raised"


class TimedOutValue(BaseModel):
    """The application was still pending at a measured deadline."""

    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["timed_out"] = "timed_out"
    deadline_ms: int = Field(gt=0)
    progress: JsonValue = None


ValueObservation = Annotated[
    ObservedValue | RaisedValue | TimedOutValue | UnavailableValue, Field(discriminator="status")
]
AbsoluteTolerance = Annotated[float | None, Field(gt=0, allow_inf_nan=False)]
FieldTolerance = Annotated[float, Field(gt=0, allow_inf_nan=False)]


def _decode_pointer(pointer: str) -> tuple[str, ...]:
    if pointer == "":
        return ()
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/"))


def _is_pointer(pointer: str, *, root_allowed: bool = False) -> bool:
    return (root_allowed and pointer == "") or (
        pointer.startswith("/") and not re.search(r"~(?![01])", pointer)
    )


def _encode_pointer(path: tuple[str, ...]) -> str:
    return "".join("/" + part.replace("~", "~0").replace("/", "~1") for part in path)


class _CheckIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class NumericRelationSelector(BaseModel):
    """Select elements by exact equality to a scalar JSON field."""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    equals: str | int | float | bool | None

    @field_validator("path")
    @classmethod
    def validate_pointer(cls, pointer: str) -> str:
        if not _is_pointer(pointer, root_allowed=True):
            raise ValueError("selector path must be a JSON pointer")
        return pointer

    @field_validator("equals")
    @classmethod
    def validate_scalar(cls, value):
        if isinstance(value, float) and not isfinite(value):
            raise ValueError("selector value must be finite")
        return value


class _ValueCheckIdentity(_CheckIdentity):
    absolute_tolerance: AbsoluteTolerance = None
    absolute_tolerances_at: dict[str, FieldTolerance] = Field(default_factory=dict)
    relative_tolerances_at: dict[str, FieldTolerance] = Field(default_factory=dict)
    unordered: bool = False
    unordered_paths: list[str] = Field(default_factory=list)
    allow_extra_fields_at: list[str] = Field(default_factory=list)
    null_equals_missing_at: list[str] = Field(default_factory=list)
    item_fields: list[str] = Field(default_factory=list)
    candidate_subset: bool = False
    select_items: NumericRelationSelector | None = None
    select_items_at: dict[str, NumericRelationSelector] = Field(default_factory=dict)

    @field_validator("absolute_tolerances_at", "relative_tolerances_at")
    @classmethod
    def validate_tolerance_paths(cls, tolerances: dict[str, float]) -> dict[str, float]:
        if any(not _is_pointer(pointer) for pointer in tolerances):
            raise ValueError("field tolerances must use non-root JSON pointers")
        return tolerances

    @field_validator("item_fields")
    @classmethod
    def validate_item_fields(cls, pointers: list[str]) -> list[str]:
        if any(not _is_pointer(pointer) for pointer in pointers):
            raise ValueError("item_fields must contain non-root JSON pointers")
        if len(pointers) != len(set(pointers)):
            raise ValueError("item_fields must contain distinct pointers")
        return sorted(pointers)

    @field_validator("unordered_paths")
    @classmethod
    def validate_unordered_paths(cls, pointers: list[str]) -> list[str]:
        if any(not _is_pointer(pointer) for pointer in pointers):
            raise ValueError("unordered_paths must contain non-root JSON pointers")
        ordered_paths = sorted(map(_decode_pointer, pointers))
        if any(right[: len(left)] == left for left, right in zip(ordered_paths, ordered_paths[1:])):
            raise ValueError("unordered_paths must be distinct and cannot contain one another")
        return sorted(pointers)

    @field_validator("allow_extra_fields_at")
    @classmethod
    def validate_object_paths(cls, pointers: list[str]) -> list[str]:
        if any(not _is_pointer(pointer, root_allowed=True) for pointer in pointers):
            raise ValueError("allow_extra_fields_at must contain JSON pointers")
        if len(pointers) != len(set(pointers)):
            raise ValueError("allow_extra_fields_at must contain distinct pointers")
        return sorted(pointers)

    @field_validator("null_equals_missing_at")
    @classmethod
    def validate_null_paths(cls, pointers: list[str]) -> list[str]:
        if any(not _is_pointer(pointer) for pointer in pointers):
            raise ValueError("null_equals_missing_at must contain non-root JSON pointers")
        ordered = sorted(map(_decode_pointer, pointers))
        if any(right[: len(left)] == left for left, right in zip(ordered, ordered[1:])):
            raise ValueError(
                "null_equals_missing_at paths must be distinct and cannot contain one another"
            )
        return sorted(pointers)

    @field_validator("select_items_at")
    @classmethod
    def validate_selected_paths(cls, rules: dict[str, NumericRelationSelector]):
        if any(not _is_pointer(pointer) for pointer in rules):
            raise ValueError("select_items_at must use non-root JSON pointers")
        locations = sorted(map(_decode_pointer, rules))
        if any(right[: len(left)] == left for left, right in zip(locations, locations[1:])):
            raise ValueError("select_items_at paths cannot contain one another")
        return rules

    @model_validator(mode="after")
    def validate_order_mode(self):
        if self.select_items_at:
            if (self.unordered or self.candidate_subset or self.select_items is not None
                    or self.item_fields or self.absolute_tolerance is not None):
                raise ValueError("select_items_at requires an ordered comparison of the full value")
            selected = tuple(map(_decode_pointer, self.select_items_at))
            for path in map(_decode_pointer, self.unordered_paths):
                if any(item[: len(path)] == path or path[: len(item)] == item for item in selected):
                    raise ValueError("unordered paths cannot overlap selected arrays")
            for path in map(_decode_pointer, (
                self.absolute_tolerances_at.keys() | self.relative_tolerances_at.keys()
                | set(self.allow_extra_fields_at) | set(self.null_equals_missing_at)
            )):
                if any(path[: len(item)] == item for item in selected):
                    raise ValueError("other field rules cannot apply at or below selected arrays")
            for path in map(_decode_pointer, self.null_equals_missing_at):
                if any(item[: len(path)] == path for item in selected):
                    raise ValueError("null field rules cannot contain selected arrays")
        if self.select_items is not None and (
            self.unordered
            or self.candidate_subset
            or self.unordered_paths
            or self.allow_extra_fields_at
            or self.null_equals_missing_at
            or self.absolute_tolerance is not None
            or self.absolute_tolerances_at
            or self.relative_tolerances_at
        ):
            raise ValueError("select_items can only combine with item_fields")
        if self.candidate_subset and self.unordered:
            raise ValueError("candidate_subset already compares items without regard to order")
        if self.candidate_subset and (
            self.unordered_paths
            or self.allow_extra_fields_at
            or self.null_equals_missing_at
            or self.absolute_tolerance is not None
            or self.absolute_tolerances_at
            or self.relative_tolerances_at
        ):
            raise ValueError("candidate_subset can only combine with item_fields")
        if self.item_fields and (
            self.unordered_paths
            or self.allow_extra_fields_at
            or self.null_equals_missing_at
            or self.absolute_tolerance is not None
            or self.absolute_tolerances_at
            or self.relative_tolerances_at
        ):
            raise ValueError("item_fields only combines with root unordered comparison")
        if self.unordered and self.unordered_paths:
            raise ValueError("use unordered or unordered_paths")
        array_paths = [()] if self.unordered else list(map(_decode_pointer, self.unordered_paths))
        object_paths = list(map(_decode_pointer, self.allow_extra_fields_at))
        for object_path in object_paths:
            if any(object_path[: len(array)] == array for array in array_paths):
                raise ValueError("object field rules cannot apply at or below an unordered array")
        for field_path in map(
            _decode_pointer, self.absolute_tolerances_at.keys() | self.relative_tolerances_at.keys()
        ):
            if any(field_path[: len(array)] == array for array in array_paths):
                raise ValueError("numeric tolerances cannot apply at or below an unordered array")
        for nullable in map(_decode_pointer, self.null_equals_missing_at):
            if any(
                nullable[: len(array)] == array or array[: len(nullable)] == nullable
                for array in array_paths
            ):
                raise ValueError("null field rules cannot overlap unordered array paths")
            if any(path[: len(nullable)] == nullable for path in object_paths):
                raise ValueError("object subset rules cannot apply at or below a null field path")
        return self


class ValueCheck(_ValueCheckIdentity):
    """One expected JSON value and two observations of the same contract."""

    expected: JsonValue
    base: ValueObservation
    head: ValueObservation


class _ExpectedExceptionCheck(_ValueCheckIdentity):
    expected_exception: ExceptionSpec

    @model_validator(mode="after")
    def validate_exception_policy(self):
        if (
            self.absolute_tolerance is not None
            or self.absolute_tolerances_at
            or self.relative_tolerances_at
            or self.unordered
            or self.unordered_paths
            or self.allow_extra_fields_at
            or self.null_equals_missing_at
            or self.item_fields
            or self.candidate_subset
            or self.select_items is not None
            or self.select_items_at
        ):
            raise ValueError("value comparison options do not apply to expected exceptions")
        return self


class ExceptionCheck(_ExpectedExceptionCheck):
    """One expected application exception and observations on two revisions."""

    base: ValueObservation
    head: ValueObservation


def _validate_relation_pointer(pointer: str) -> str:
    if not _is_pointer(pointer, root_allowed=True):
        raise ValueError("numeric relation operands must be JSON pointers")
    return pointer


class NumericSum(BaseModel):
    """An exact sum of explicitly named numeric fields."""

    model_config = ConfigDict(extra="forbid", strict=True)

    sum: Annotated[list[str], Field(min_length=1)]

    @field_validator("sum")
    @classmethod
    def validate_fields(cls, paths: list[str]) -> list[str]:
        return sorted(map(_validate_relation_pointer, paths))


class NumericArraySum(BaseModel):
    """Sum array items or fields within items selected by a scalar value."""

    model_config = ConfigDict(extra="forbid", strict=True)

    sum_array: str
    item: str = ""
    where: NumericRelationSelector | None = None

    @field_validator("sum_array", "item")
    @classmethod
    def validate_pointer(cls, pointer: str) -> str:
        return _validate_relation_pointer(pointer)


class NumericArrayCount(BaseModel):
    """Count array members, optionally by distinct JSON value."""

    model_config = ConfigDict(extra="forbid", strict=True)

    count_array: str
    distinct: bool = False
    item: str = ""
    where: NumericRelationSelector | None = None

    @field_validator("count_array", "item")
    @classmethod
    def validate_pointer(cls, pointer: str) -> str:
        return _validate_relation_pointer(pointer)


class NumericArrayExtreme(BaseModel):
    """Select the minimum or maximum numeric value from an array."""

    model_config = ConfigDict(extra="forbid", strict=True)

    extreme: Literal["min", "max"]
    array: str
    item: str = ""

    @field_validator("array", "item")
    @classmethod
    def validate_pointer(cls, pointer: str) -> str:
        return _validate_relation_pointer(pointer)


NumericOperand = str | NumericSum | NumericArraySum | NumericArrayCount | NumericArrayExtreme


class NumericRelation(BaseModel):
    """Compare numeric fields and aggregates within one observed output."""

    model_config = ConfigDict(extra="forbid", strict=True)

    left: NumericOperand
    operator: Literal["<", "<=", "==", "!=", ">=", ">"]
    right: NumericOperand
    for_each: str | None = None
    where: NumericRelationSelector | None = None
    compare_previous: bool = False
    group_by: str | None = None

    @field_validator("for_each", "group_by")
    @classmethod
    def validate_collection(cls, pointer: str | None) -> str | None:
        return _validate_relation_pointer(pointer) if pointer is not None else None

    @model_validator(mode="after")
    def validate_collection_options(self):
        if self.where is not None and self.for_each is None:
            raise ValueError("numeric relation where requires for_each")
        if self.compare_previous and self.for_each is None:
            raise ValueError("numeric relation compare_previous requires for_each")
        if self.group_by is not None and not self.compare_previous:
            raise ValueError("numeric relation group_by requires compare_previous")
        return self

    @field_validator("left", "right")
    @classmethod
    def validate_pointer(cls, operand: NumericOperand) -> NumericOperand:
        return _validate_relation_pointer(operand) if isinstance(operand, str) else operand


class _NumericRelationIdentity(_CheckIdentity):
    relation: NumericRelation


class NumericRelationCheck(_NumericRelationIdentity):
    """One numerical relation evaluated within the output of each revision."""

    base: ValueObservation
    head: ValueObservation


class NumericRelationRunCheck(_NumericRelationIdentity):
    """A numerical relation check executed on one revision."""

    definition_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    observation: ValueObservation


class PathObservations(BaseModel):
    """Two paths that should agree within a single revision."""

    model_config = ConfigDict(extra="forbid", strict=True)

    reference: ValueObservation
    candidate: ValueObservation


class EquivalenceCheck(_ValueCheckIdentity):
    """Observe the agreement of a reference and candidate path on each revision."""

    base: PathObservations
    head: PathObservations


class ValueRunCheck(_ValueCheckIdentity):
    """An expected-value check executed on one revision."""

    definition_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected: JsonValue
    observation: ValueObservation


class ExceptionRunCheck(_ExpectedExceptionCheck):
    """An expected exception check executed on one revision."""

    definition_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    observation: ValueObservation


class EquivalenceRunCheck(_ValueCheckIdentity):
    """A path comparison executed on one revision."""

    definition_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    paths: PathObservations


class ValueRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    revision: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    checks: list[ValueRunCheck | ExceptionRunCheck | EquivalenceRunCheck | NumericRelationRunCheck]


def _canonical(value: JsonValue) -> str:
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _preview(encoded: str) -> str:
    if len(encoded) <= 200:
        return encoded
    return f"{encoded[:200]}… (sha256 {sha256(encoded.encode()).hexdigest()})"


_MISSING = object()


def _first_difference(
    reference,
    candidate,
    path=(),
    unordered_paths=frozenset(),
    object_subset_paths=frozenset(),
    nullable_fields=None,
    tolerances=None,
):
    if type(reference) is not type(candidate):
        return path, reference, candidate
    if isinstance(reference, dict):
        keys = (
            reference.keys() if path in object_subset_paths else reference.keys() | candidate.keys()
        )
        optional = nullable_fields.get(path, ()) if nullable_fields else ()
        if optional:
            keys = keys | optional
        for key in sorted(keys):
            left, right = reference.get(key, _MISSING), candidate.get(key, _MISSING)
            if key in optional and (
                (left is None and right is _MISSING) or (left is _MISSING and right is None)
            ):
                continue
            difference = _first_difference(
                left,
                right,
                (*path, key),
                unordered_paths,
                object_subset_paths,
                nullable_fields,
                tolerances,
            )
            if difference is not None:
                return difference
    elif isinstance(reference, list):
        if path in unordered_paths:
            return (
                None
                if _multiset(reference) == _multiset(candidate)
                else (path, reference, candidate)
            )
        for index, (left, right) in enumerate(zip(reference, candidate)):
            difference = _first_difference(
                left,
                right,
                (*path, str(index)),
                unordered_paths,
                object_subset_paths,
                nullable_fields,
                tolerances,
            )
            if difference is not None:
                return difference
        if len(reference) != len(candidate):
            index = min(len(reference), len(candidate))
            left = reference[index] if index < len(reference) else _MISSING
            right = candidate[index] if index < len(candidate) else _MISSING
            return (*path, str(index)), left, right
    elif reference != candidate or (
        isinstance(reference, float) and repr(reference) != repr(candidate)
    ):
        if (
            tolerances
            and path in tolerances
            and _within_tolerance(reference, candidate, *tolerances[path])
        ):
            return None
        return path, reference, candidate
    return None


def _difference_evidence(difference, left_label: str, right_label: str) -> str:
    path, left, right = difference
    pointer = _encode_pointer(path)

    def preview(value):
        return "<missing>" if value is _MISSING else _preview(_canonical(value))

    return (
        f"First difference at {_preview(json.dumps(pointer))}. "
        f"{left_label} {preview(left)}. {right_label} {preview(right)}."
    )


def _within_tolerance(
    reference: JsonValue,
    candidate: JsonValue,
    tolerance: float | None,
    relative: float | None = None,
) -> bool:
    if (
        (tolerance is None and relative is None)
        or type(reference) not in (int, float)
        or type(candidate) is not type(reference)
    ):
        return False
    expected = Fraction(str(reference))
    absolute_bound = Fraction(str(tolerance)) if tolerance is not None else Fraction(0)
    relative_bound = (
        abs(expected) * Fraction(str(relative)) if relative is not None else Fraction(0)
    )
    return abs(expected - Fraction(str(candidate))) <= max(absolute_bound, relative_bound)


def _multiset(values: list[JsonValue]) -> Counter[str]:
    return Counter(map(_canonical, values))


def _compare_unordered(
    reference: list[JsonValue], candidate: list[JsonValue], right_label: str
) -> tuple[str, str]:
    left, right = _multiset(reference), _multiset(candidate)
    if left == right:
        return "pass", f"{right_label} matched all {left.total()} array items by count."

    differences = []
    for label, items in (("missing", left - right), ("extra", right - left)):
        if items:
            first = min(items)
            differences.append(
                f"{items.total()} {label} items (first value {_preview(first)}, count {items[first]})."
            )
    return "fail", f"{right_label} array has " + " ".join(differences)


def _normalize_reference(
    value: JsonValue,
    unordered_paths: frozenset[tuple[str, ...]],
    object_subset_paths: frozenset[tuple[str, ...]],
    nullable_paths: frozenset[tuple[str, ...]],
) -> JsonValue:
    remaining = (
        dict.fromkeys(unordered_paths, "unordered path")
        | dict.fromkeys(object_subset_paths, "object subset path")
        | dict.fromkeys((path[:-1] for path in nullable_paths), "null field parent")
    )

    def invalid(path, label):
        kind = "array" if label == "unordered path" else "object"
        return ValueError(f"{label} {_encode_pointer(path)!r} must identify a reference {kind}")

    def visit(node, path):
        kind = remaining.pop(path, None)
        if kind == "unordered path":
            if not isinstance(node, list):
                raise invalid(path, kind)
            return sorted(node, key=_canonical)
        if kind is not None and not isinstance(node, dict):
            raise invalid(path, kind)
        if isinstance(node, dict):
            return {
                key: visit(child, (*path, key))
                for key, child in node.items()
                if child is not None or (*path, key) not in nullable_paths
            }
        if isinstance(node, list):
            return [visit(child, (*path, str(index))) for index, child in enumerate(node)]
        return node

    normalized = visit(value, ())
    if remaining:
        missing = min(remaining)
        raise invalid(missing, remaining[missing])
    return normalized


def _compare(
    reference: JsonValue,
    candidate: JsonValue,
    check: _ValueCheckIdentity,
    left_label: str,
    right_label: str,
) -> tuple[str, str]:
    if check.item_fields or check.candidate_subset or check.select_items is not None:
        return _compare_arrays(reference, candidate, check, left_label, right_label)
    if check.unordered and isinstance(reference, list) and isinstance(candidate, list):
        return _compare_unordered(reference, candidate, right_label)

    left_indices = right_indices = {}
    if check.select_items_at:
        try:
            reference, left_indices = _select_nested_arrays(reference, check.select_items_at, left_label)
            candidate, right_indices = _select_nested_arrays(candidate, check.select_items_at, right_label)
        except ValueError as exc:
            return "fail", str(exc)
    left, right = _canonical(reference), _canonical(candidate)
    tolerance = check.absolute_tolerance
    tolerance_paths = check.absolute_tolerances_at.keys() | check.relative_tolerances_at.keys()
    _validate_tolerance_reference(reference, tolerance_paths)
    tolerances = {
        _decode_pointer(path): (
            check.absolute_tolerances_at.get(path),
            check.relative_tolerances_at.get(path),
        )
        for path in tolerance_paths
    }
    approximate = left != right and _within_tolerance(reference, candidate, tolerance)
    locations = frozenset(map(_decode_pointer, check.unordered_paths))
    object_subsets = frozenset(map(_decode_pointer, check.allow_extra_fields_at))
    nullable = frozenset(map(_decode_pointer, check.null_equals_missing_at))
    if locations or object_subsets or nullable:
        _normalize_reference(reference, locations, object_subsets, nullable)
    nullable_fields = defaultdict(set)
    for path in nullable:
        nullable_fields[path[:-1]].add(path[-1])
    difference = (
        _first_difference(
            reference,
            candidate,
            unordered_paths=locations,
            object_subset_paths=object_subsets,
            nullable_fields=nullable_fields,
            tolerances=tolerances,
        )
        if left != right
        else None
    )
    if left == right or approximate or difference is None:
        evidence = f"{left_label} {_preview(left)}. {right_label} {_preview(right)}."
        if approximate:
            evidence += f" Absolute tolerance {tolerance} satisfied."
        if left != right and tolerances:
            evidence += " Declared field tolerances satisfied."
        if left != right and locations:
            evidence += " Declared arrays match by item count."
        if left != right and object_subsets:
            evidence += " Required fields match at declared object paths."
        if left != right and nullable:
            evidence += " Null and missing fields compare equally at declared paths."
        if check.select_items_at:
            evidence += " Selected arrays match in order."
        return "pass", evidence

    path, before, after = difference
    if path in locations and isinstance(before, list) and isinstance(after, list):
        _, details = _compare_unordered(before, after, right_label)
        return (
            "fail",
            f"First difference at {_preview(json.dumps(_encode_pointer(path)))}. {details}",
        )

    evidence = _difference_evidence(difference, left_label, right_label)
    for array_path, indices in left_indices.items():
        if len(path) > len(array_path) and path[: len(array_path)] == array_path:
            evidence += _selected_item_locations(
                path, array_path, indices, right_indices[array_path], left_label, right_label,
            )
            break
    absolute, relative = tolerances.get(path, (tolerance, None))
    if absolute is not None:
        evidence += f" Absolute tolerance {absolute} applies to matching scalar numeric types."
    if relative is not None:
        evidence += f" Relative tolerance {relative} is scaled by the magnitude of the reference."
    return "fail", evidence


def _describe_outcome(outcome: JsonValue | ExceptionSpec | TimedOutValue) -> str:
    if isinstance(outcome, TimedOutValue):
        return f"did not complete within {outcome.deadline_ms} ms"
    if isinstance(outcome, ExceptionSpec):
        detail = f"raised {_preview(_canonical(outcome.exception_type))}"
        if outcome.message is not None:
            detail += f" with message {_preview(_canonical(outcome.message))}"
        if outcome.cause_types is not None:
            detail += f" with explicit cause types {_preview(_canonical(outcome.cause_types))}"
        return detail
    return f"returned {_preview(_canonical(outcome))}"


def _compare_outcomes(
    expected: JsonValue | ExceptionSpec,
    observed: ObservedValue | RaisedValue | TimedOutValue,
    check: _ValueCheckIdentity,
    left_label: str,
    right_label: str,
    *,
    exact_exception_message: bool = False,
) -> tuple[str, str]:
    if isinstance(observed, ObservedValue) and not isinstance(expected, ExceptionSpec):
        return _compare(expected, observed.value, check, left_label, right_label)
    observed_outcome = observed.value if isinstance(observed, ObservedValue) else observed
    evidence = (
        f"{left_label} {_describe_outcome(expected)}. "
        f"{right_label} {_describe_outcome(observed_outcome)}."
    )
    if (
        check.item_fields
        or check.candidate_subset
        or check.select_items is not None
        or check.select_items_at
        or not isinstance(expected, ExceptionSpec)
        or not isinstance(observed, RaisedValue)
        or expected.exception_type != observed.exception_type
        or (
            expected.message != observed.message
            and (expected.message is not None or exact_exception_message)
        )
    ):
        return "fail", evidence
    if expected.cause_types is None:
        return "pass", evidence
    if observed.cause_types is None:
        return "error", f"{evidence} {right_label} did not record explicit cause types."
    return ("pass" if expected.cause_types == observed.cause_types else "fail"), evidence


def _application_outcome(observed: ValueObservation) -> ApplicationOutcome | None:
    if isinstance(observed, ObservedValue):
        return ReturnedOutcome()
    if isinstance(observed, RaisedValue):
        return RaisedOutcome(exception_type=observed.exception_type)
    if isinstance(observed, TimedOutValue):
        return TimedOutOutcome(deadline_ms=observed.deadline_ms)
    return None


def _observe(
    observed: ValueObservation,
    expected: JsonValue | ExceptionSpec,
    revision: str,
    definition: str,
    check: _ValueCheckIdentity,
) -> CheckObservation:
    if not isinstance(observed, UnavailableValue):
        status, evidence = _compare_outcomes(expected, observed, check, "Expected", "Observed")
    else:
        status, evidence = observed.status, observed.evidence
    return CheckObservation(
        revision=revision,
        definition_sha256=definition,
        status=status,
        evidence=evidence,
        outcome=_application_outcome(observed),
    )


def _observe_paths(
    paths: PathObservations,
    revision: str,
    definition: str,
    check: _ValueCheckIdentity,
) -> CheckObservation:
    reference, candidate = paths.reference, paths.candidate
    if isinstance(reference, TimedOutValue):
        status, evidence = "error", f"Reference {_describe_outcome(reference)}."
    elif not isinstance(reference, UnavailableValue) and not isinstance(candidate, UnavailableValue):
        expected = reference if isinstance(reference, RaisedValue) else reference.value
        status, evidence = _compare_outcomes(
            expected, candidate, check, "Reference", "Candidate", exact_exception_message=True
        )
    else:
        missing = [
            (name, item)
            for name, item in (("Reference", reference), ("Candidate", candidate))
            if isinstance(item, UnavailableValue)
        ]
        unavailable = {item.status for _, item in missing}
        status = next(s for s in ("error", "skipped", "not_applicable") if s in unavailable)
        evidence = " ".join(f"{name} {item.status}. {item.evidence}" for name, item in missing)
    return CheckObservation(
        revision=revision,
        definition_sha256=definition,
        status=status,
        evidence=evidence,
    )


_COMPARISONS = {
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
    ">=": operator.ge,
    ">": operator.gt,
}


def _follow_pointer(value, pointer):
    for part in _decode_pointer(pointer):
        if isinstance(value, dict):
            value = value.get(part, _MISSING)
            continue
        if (
            not isinstance(value, list)
            or not part.isascii()
            or not part.isdecimal()
            or (part.startswith("0") and part != "0")
            or len(part) > len(str(len(value)))
        ):
            return _MISSING
        index = int(part)
        if index >= len(value):
            return _MISSING
        value = value[index]
    return value


def _project_array_fields(
    value: JsonValue, pointers: list[str], label: str,
    selector: NumericRelationSelector | None = None,
    *, array_path: tuple[str, ...] = (),
) -> tuple[list[JsonValue], Sequence[int]]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array for item comparison.")
    if not pointers and selector is None:
        return value, range(len(value))
    projected: list[JsonValue] = []
    positions = []
    for index, item in enumerate(value):
        if selector is not None:
            selected = _matches_selector(item, selector)
            if selected is None:
                raise ValueError(f"{label}. {_missing_selector_evidence(array_path, index, selector)}")
            if not selected:
                continue
            positions.append(index)
        if not pointers:
            projected.append(item)
            continue
        fields = {}
        for pointer in pointers:
            member = _follow_pointer(item, pointer)
            if member is _MISSING:
                location = _encode_pointer((str(index), *_decode_pointer(pointer)))
                raise ValueError(
                    f"{label} missing selected field at {_preview(json.dumps(location))}."
                )
            fields[pointer] = member
        projected.append(fields)
    return projected, positions if selector is not None else range(len(projected))


def _select_nested_arrays(
    value: JsonValue, rules: dict[str, NumericRelationSelector], label: str,
) -> tuple[JsonValue, dict[tuple[str, ...], Sequence[int]]]:
    remaining = {_decode_pointer(path): rule for path, rule in rules.items()}
    indices = {}

    def visit(node, path):
        if not remaining:
            return node
        if selector := remaining.pop(path, None):
            if not isinstance(node, list):
                location = _preview(json.dumps(_encode_pointer(path)))
                raise ValueError(f"{label} must contain an array at {location}.")
            projected, indices[path] = _project_array_fields(
                node, [], label, selector, array_path=path
            )
            return projected
        if isinstance(node, dict):
            return {key: visit(child, (*path, key)) for key, child in node.items()}
        if isinstance(node, list):
            return [visit(child, (*path, str(index))) for index, child in enumerate(node)]
        return node

    transformed = visit(value, ())
    if remaining:
        location = _preview(json.dumps(_encode_pointer(min(remaining))))
        raise ValueError(f"{label} missing selected array at {location}.")
    return transformed, indices


def _selected_item_locations(
    path: tuple[str, ...], array_path: tuple[str, ...],
    left_indices: Sequence[int], right_indices: Sequence[int], left_label: str, right_label: str,
) -> str:
    depth = len(array_path)
    index = int(path[depth])
    positions = []
    for indices, label in ((left_indices, left_label), (right_indices, right_label)):
        if index < len(indices):
            original = _encode_pointer((*array_path, str(indices[index]), *path[depth + 1 :]))
            positions.append(f"{label} original path {_preview(json.dumps(original))}.")
        else:
            positions.append(f"{label} has no item at the selected position.")
    return " " + " ".join(positions)


def _compare_array_subset(
    reference: list[JsonValue], candidate: list[JsonValue], left_label: str, right_label: str
) -> tuple[str, str]:
    remaining = _multiset(reference)
    for index, member in enumerate(candidate):
        key = _canonical(member)
        if remaining[key] <= 0:
            return (
                "fail",
                f'{right_label} item at "/{index}" exceeds the count allowed by {left_label}. '
                f"Item {_preview(key)}.",
            )
        remaining[key] -= 1
    return "pass", f"All {len(candidate)} {right_label} array items are allowed by {left_label}."


def _compare_arrays(
    reference: JsonValue,
    candidate: JsonValue,
    check: _ValueCheckIdentity,
    left_label: str,
    right_label: str,
) -> tuple[str, str]:
    try:
        left, left_indices = _project_array_fields(
            reference, check.item_fields, left_label, check.select_items
        )
        right, right_indices = _project_array_fields(
            candidate, check.item_fields, right_label, check.select_items
        )
    except ValueError as exc:
        return "fail", str(exc)
    if check.candidate_subset:
        return _compare_array_subset(left, right, left_label, right_label)
    if check.unordered:
        return _compare_unordered(left, right, f"{right_label} projected")
    difference = _first_difference(left, right)
    if difference is None:
        if check.select_items is not None:
            return "pass", f"{right_label} matched all {len(left)} selected array items in order."
        return (
            "pass",
            f"{right_label} matched the selected fields in all {len(left)} array items in order.",
        )
    path, before, after = difference
    if check.item_fields and len(path) >= 2:
        position, field, *remainder = path
        path = (position, *_decode_pointer(field), *remainder)
    details = _difference_evidence((path, before, after), left_label, right_label)
    if check.select_items is not None:
        details = "Selected items. " + details + _selected_item_locations(
            path, (), left_indices, right_indices, left_label, right_label,
        )
    return "fail", details


def _is_finite_number(value):
    return type(value) is int or (type(value) is float and isfinite(value))


def _validate_tolerance_reference(reference, tolerances):
    for path in sorted(tolerances):
        if not _is_finite_number(_follow_pointer(reference, path)):
            raise ValueError(f"tolerance path {path!r} must identify a finite reference number")


def _relation_value(value):
    if value is _MISSING:
        return "<missing>"
    if value is None or isinstance(value, (bool, str)) or _is_finite_number(value):
        return _preview(_canonical(value))
    return f"<{type(value).__name__} value>"


def _operand_label(operand: NumericOperand) -> str:
    if isinstance(operand, str):
        return _preview(json.dumps(operand))
    if isinstance(operand, (NumericArrayCount, NumericArraySum)):
        return _preview(_canonical(operand.model_dump(exclude_none=operand.where is None)))
    return _preview(_canonical(operand.model_dump()))


def _matches_selector(item: JsonValue, selector: NumericRelationSelector) -> bool | None:
    tag = _follow_pointer(item, selector.path)
    if tag is _MISSING:
        return None
    expected = selector.equals
    if type(tag) is not type(expected):
        return False
    return repr(tag) == repr(expected) if isinstance(tag, float) else tag == expected


def _missing_selector_evidence(
    array_path: tuple[str, ...], index: int, selector: NumericRelationSelector
) -> str:
    location = _encode_pointer((*array_path, str(index), *_decode_pointer(selector.path)))
    return f"Missing selector field at {_preview(json.dumps(location))}."


def _numeric_array_count(
    value: JsonValue, operand: NumericArrayCount
) -> tuple[Fraction | None, str]:
    array = _follow_pointer(value, operand.count_array)
    if not isinstance(array, list):
        return None, f"expected an array at {operand.count_array!r}, got {_relation_value(array)}"
    if not operand.distinct and not operand.item and operand.where is None:
        return Fraction(len(array)), f"count {len(array)}"

    collection_path = _decode_pointer(operand.count_array)
    item_path = _decode_pointer(operand.item)
    first_indices: dict[str, int] = {}
    duplicate: tuple[int, int] | None = None
    matched = 0
    for index, item in enumerate(array):
        if operand.where is not None:
            selected = _matches_selector(item, operand.where)
            if selected is None:
                return None, _missing_selector_evidence(collection_path, index, operand.where)
            if not selected:
                continue
        matched += 1
        member = _follow_pointer(item, operand.item)
        if member is _MISSING:
            location = _encode_pointer((*collection_path, str(index), *item_path))
            return None, f"missing member at {_preview(json.dumps(location))}"
        if operand.distinct:
            try:
                key = _canonical(member)
            except ValueError:
                location = _encode_pointer((*collection_path, str(index), *item_path))
                return None, f"invalid JSON member at {_preview(json.dumps(location))}"
            first_index = first_indices.setdefault(key, index)
            if first_index != index and duplicate is None:
                duplicate = (first_index, index)

    if not operand.distinct:
        detail = f"count {matched}"
        if operand.where is not None:
            detail += f" matching members of {len(array)}"
        return Fraction(matched), detail
    members = "members" if operand.where is None else "matching members"
    evidence = f"distinct count {len(first_indices)} from {matched} {members}"
    if duplicate is not None:
        first, second = (
            _preview(json.dumps(_encode_pointer((*collection_path, str(index), *item_path))))
            for index in duplicate
        )
        evidence += f", first repeated value at {first} and {second}"
    return Fraction(len(first_indices)), evidence


def _numeric_array_extreme(
    value: JsonValue, operand: NumericArrayExtreme
) -> tuple[Fraction | None, str]:
    items = _follow_pointer(value, operand.array)
    if not isinstance(items, list) or not items:
        explanation = "empty array" if items == [] else _relation_value(items)
        return None, f"expected a nonempty array at {operand.array!r}, got {explanation}"
    array_path = _decode_pointer(operand.array)
    item_path = _decode_pointer(operand.item)
    before = operator.lt if operand.extreme == "min" else operator.gt
    chosen = None
    selected_index = 0
    for index, entry in enumerate(items):
        number = _follow_pointer(entry, operand.item)
        if not _is_finite_number(number):
            location = _encode_pointer((*array_path, str(index), *item_path))
            return (
                None,
                f"non-numeric member at {_preview(json.dumps(location))} ({_relation_value(number)})",
            )
        exact = Fraction(str(number))
        if chosen is None or before(exact, chosen):
            chosen, selected_index = exact, index
    location = _encode_pointer((*array_path, str(selected_index), *item_path))
    return chosen, f"{operand.extreme} {_preview(str(chosen))} at {_preview(json.dumps(location))}"


def _numeric_array_sum(
    value: JsonValue, operand: NumericArraySum
) -> tuple[Fraction | None, str]:
    array = _follow_pointer(value, operand.sum_array)
    if not isinstance(array, list):
        return None, f"expected an array at {operand.sum_array!r}, got {_relation_value(array)}"
    array_path = _decode_pointer(operand.sum_array)
    item_path = _decode_pointer(operand.item)
    aggregate = Fraction(0)
    matched = 0
    for index, entry in enumerate(array):
        if operand.where is not None:
            selected = _matches_selector(entry, operand.where)
            if selected is None:
                return None, _missing_selector_evidence(array_path, index, operand.where)
            if not selected:
                continue
        item = _follow_pointer(entry, operand.item)
        if not _is_finite_number(item):
            if operand.where is None:
                label = f"item {index} at {operand.item!r}"
                return None, f"non-numeric member {label} ({_relation_value(item)})"
            location = _encode_pointer((*array_path, str(index), *item_path))
            return (
                None,
                f"non-numeric member at {_preview(json.dumps(location))} ({_relation_value(item)})",
            )
        aggregate += Fraction(str(item))
        matched += 1
    description = f"{matched} members" if operand.where is None else (
        f"{matched} matching members of {len(array)}"
    )
    return aggregate, f"sum {_preview(str(aggregate))} from {description}"


def _numeric_operand(value: JsonValue, operand: NumericOperand) -> tuple[Fraction | None, str]:
    if isinstance(operand, str):
        item = _follow_pointer(value, operand)
        return (Fraction(str(item)) if _is_finite_number(item) else None, _relation_value(item))
    if isinstance(operand, NumericArrayCount):
        return _numeric_array_count(value, operand)
    if isinstance(operand, NumericArrayExtreme):
        return _numeric_array_extreme(value, operand)
    if isinstance(operand, NumericArraySum):
        return _numeric_array_sum(value, operand)
    aggregate = Fraction(0)
    for path in operand.sum:
        item = _follow_pointer(value, path)
        if not _is_finite_number(item):
            return None, f"non-numeric member {path} ({_relation_value(item)})"
        aggregate += Fraction(str(item))
    return aggregate, f"sum {_preview(str(aggregate))} from {len(operand.sum)} members"


def _evaluate_relation(
    left_value: JsonValue, right_value: JsonValue, relation: NumericRelation
) -> tuple[str, str]:
    left, left_evidence = _numeric_operand(left_value, relation.left)
    right, right_evidence = _numeric_operand(right_value, relation.right)
    evidence = (
        f"Numeric relation {_operand_label(relation.left)} "
        f"{relation.operator} {_operand_label(relation.right)}. "
        f"Observed left {left_evidence} and right {right_evidence}."
    )
    if left is None or right is None:
        return "fail", evidence + " Both operands must resolve to finite numbers."
    matches = _COMPARISONS[relation.operator](left, right)
    return ("pass" if matches else "fail"), evidence


def _evaluate_collection(
    value: JsonValue, relation: NumericRelation, pointer: str
) -> tuple[str, str]:
    collection = _follow_pointer(value, pointer)
    if not isinstance(collection, list):
        return (
            "fail",
            f"Expected an array at {_preview(json.dumps(pointer))}. Observed {_relation_value(collection)}.",
        )
    collection_path = _decode_pointer(pointer)
    selector = relation.where
    matched = 0
    previous: dict[str, tuple[int, JsonValue]] = {}
    group_by = relation.group_by
    group_path = _decode_pointer(group_by) if group_by is not None else ()
    for index, item in enumerate(collection):
        if selector is not None:
            selected = _matches_selector(item, selector)
            if selected is None:
                return "fail", _missing_selector_evidence(collection_path, index, selector)
            if not selected:
                continue
        matched += 1
        right_value = item
        previous_index = None
        if relation.compare_previous:
            group_key = ""
            if group_by is not None:
                group = _follow_pointer(item, group_by)
                if not (
                    group is None or isinstance(group, (bool, str)) or _is_finite_number(group)
                ):
                    location = _encode_pointer((*collection_path, str(index), *group_path))
                    return (
                        "fail",
                        f"Expected a scalar group key at {_preview(json.dumps(location))}.",
                    )
                group_key = _canonical(group)
            prior = previous.get(group_key)
            previous[group_key] = index, item
            if prior is None:
                continue
            previous_index, right_value = prior
        status, evidence = _evaluate_relation(item, right_value, relation)
        if status == "fail":
            location = _encode_pointer((*collection_path, str(index)))
            if previous_index is not None:
                earlier = _encode_pointer((*collection_path, str(previous_index)))
                return "fail", (
                    f"Relation failed at {_preview(json.dumps(location))} "
                    f"with previous element {_preview(json.dumps(earlier))}. {evidence}"
                )
            return "fail", f"Relation failed at {_preview(json.dumps(location))}. {evidence}"
    if relation.compare_previous:
        grouped = f" across {len(previous)} groups" if group_by is not None else ""
        return (
            "pass",
            f"Relation held for {matched - len(previous)} consecutive pairs among {matched} "
            f"matching array elements{grouped} at {_preview(json.dumps(pointer))}.",
        )
    if selector is not None:
        return (
            "pass",
            f"Relation held for {matched} matching array elements of {len(collection)} at {_preview(json.dumps(pointer))}.",
        )
    return (
        "pass",
        f"Relation held for {len(collection)} array elements at {_preview(json.dumps(pointer))}.",
    )


def _observe_relation(
    observed: ValueObservation, revision: str, definition: str, relation: NumericRelation
) -> CheckObservation:
    if isinstance(observed, UnavailableValue):
        status, evidence = observed.status, observed.evidence
    elif isinstance(observed, (RaisedValue, TimedOutValue)):
        status = "fail"
        evidence = f"Expected a result with numeric fields. Observed {_describe_outcome(observed)}."
    elif relation.for_each is None:
        status, evidence = _evaluate_relation(observed.value, observed.value, relation)
    else:
        status, evidence = _evaluate_collection(observed.value, relation, relation.for_each)
    return CheckObservation(
        revision=revision,
        definition_sha256=definition,
        status=status,
        evidence=evidence,
        outcome=_application_outcome(observed),
    )


def _definition(seed: str, check: _ValueCheckIdentity | _NumericRelationIdentity) -> str:
    if isinstance(check, _NumericRelationIdentity):
        policy = check.relation.model_dump(exclude_none=True)
        if not check.relation.compare_previous:
            policy.pop("compare_previous")
        if check.relation.where is not None:
            policy["where"] = check.relation.where.model_dump()
        for name, operand in (("left", check.relation.left), ("right", check.relation.right)):
            if isinstance(operand, (NumericArrayCount, NumericArraySum)) and operand.where is not None:
                policy[name]["where"] = operand.where.model_dump()
        identity = [
            "json-numeric-relation-v1",
            seed,
            check.id,
            policy,
        ]
        return sha256(_canonical(identity).encode()).hexdigest()
    if isinstance(check, (ValueCheck, ValueRunCheck)):
        value = check.expected
        _validate_tolerance_reference(
            value, check.absolute_tolerances_at.keys() | check.relative_tolerances_at.keys()
        )
        if check.item_fields or check.candidate_subset or check.select_items is not None:
            value, _ = _project_array_fields(
                value, check.item_fields, "Expected", check.select_items
            )
        if check.select_items_at:
            value, _ = _select_nested_arrays(value, check.select_items_at, "Expected")
        if (check.unordered or check.candidate_subset) and isinstance(value, list):
            value = sorted(value, key=_canonical)
        if check.unordered_paths or check.allow_extra_fields_at or check.null_equals_missing_at:
            value = _normalize_reference(
                value,
                frozenset(map(_decode_pointer, check.unordered_paths)),
                frozenset(map(_decode_pointer, check.allow_extra_fields_at)),
                frozenset(map(_decode_pointer, check.null_equals_missing_at)),
            )
        key = ["json-value-v1", seed, check.id, _canonical(value)]
    elif isinstance(check, _ExpectedExceptionCheck):
        exception = check.expected_exception
        key = ["json-exception-v1", seed, check.id, exception.exception_type, exception.message]
        if exception.cause_types is not None:
            key.append({"cause_types": exception.cause_types})
    else:
        key = ["json-path-equivalence-v1", seed, check.id]
    if check.absolute_tolerance is not None:
        key.append({"absolute_tolerance": check.absolute_tolerance})
    if check.absolute_tolerances_at:
        key.append({"absolute_tolerances_at": check.absolute_tolerances_at})
    if check.relative_tolerances_at:
        key.append({"relative_tolerances_at": check.relative_tolerances_at})
    if check.unordered:
        key.append({"unordered": True})
    if check.unordered_paths:
        key.append({"unordered_paths": check.unordered_paths})
    if check.allow_extra_fields_at:
        key.append({"allow_extra_fields_at": check.allow_extra_fields_at})
    if check.null_equals_missing_at:
        key.append({"null_equals_missing_at": check.null_equals_missing_at})
    if check.item_fields:
        key.append({"item_fields": check.item_fields})
    if check.candidate_subset:
        key.append({"candidate_subset": True})
    if check.select_items is not None:
        key.append({"select_items": check.select_items.model_dump()})
    if check.select_items_at:
        key.append({"select_items_at": {path: rule.model_dump()
                                      for path, rule in check.select_items_at.items()}})
    return sha256(_canonical(key).encode()).hexdigest()


def value_check_evidence(
    diff: str,
    checks: Sequence[ValueCheck | ExceptionCheck | EquivalenceCheck | NumericRelationCheck],
    *,
    base_revision: str,
    head_revision: str,
    definition_sha256: str,
) -> CheckEvidence:
    """Evaluate expected values, path agreement, or numeric relations on two revisions."""
    if len(definition_sha256) != 64 or any(c not in "0123456789abcdef" for c in definition_sha256):
        raise ValueError("definition_sha256 must contain 64 lowercase hexadecimal digits")
    if len({check.id for check in checks}) != len(checks):
        raise ValueError("value check IDs must be distinct")

    comparisons = []
    for check in checks:
        definition = _definition(definition_sha256, check)
        if isinstance(check, NumericRelationCheck):
            base = _observe_relation(check.base, base_revision, definition, check.relation)
            head = _observe_relation(check.head, head_revision, definition, check.relation)
        elif isinstance(check, EquivalenceCheck):
            base = _observe_paths(check.base, base_revision, definition, check)
            head = _observe_paths(check.head, head_revision, definition, check)
        else:
            expected = (
                check.expected_exception if isinstance(check, ExceptionCheck) else check.expected
            )
            base = _observe(check.base, expected, base_revision, definition, check)
            head = _observe(check.head, expected, head_revision, definition, check)
        comparisons.append(
            CheckComparison(
                id=check.id,
                title=check.title,
                base=base,
                head=head,
            )
        )
    return CheckEvidence(patch_sha256=sha256(diff.encode()).hexdigest(), checks=comparisons)


def _run_observations(report: ValueRun) -> dict[str, tuple[str, CheckObservation]]:
    entries = {}
    for check in report.checks:
        if check.id in entries:
            raise ValueError(f"duplicate check ID {check.id!r} in revision {report.revision!r}")
        definition = _definition(check.definition_sha256, check)
        if isinstance(check, NumericRelationRunCheck):
            observation = _observe_relation(
                check.observation, report.revision, definition, check.relation
            )
        elif isinstance(check, EquivalenceRunCheck):
            observation = _observe_paths(check.paths, report.revision, definition, check)
        else:
            expected = (
                check.expected_exception if isinstance(check, ExceptionRunCheck) else check.expected
            )
            observation = _observe(check.observation, expected, report.revision, definition, check)
        entries[check.id] = check.title, observation
    return entries


def _compare_value_runs(base: ValueRun, head: ValueRun) -> list[CheckComparison]:
    before, after = _run_observations(base), _run_observations(head)
    comparisons = []
    for identifier in sorted(before.keys() | after.keys()):
        old, new = before.get(identifier), after.get(identifier)
        title, present = new or old
        comparisons.append(
            CheckComparison(
                id=identifier,
                title=title,
                base=old[1]
                if old
                else CheckObservation(
                    revision=base.revision,
                    definition_sha256=present.definition_sha256,
                    status="skipped",
                    evidence="Check absent from the base report.",
                ),
                head=new[1]
                if new
                else CheckObservation(
                    revision=head.revision,
                    definition_sha256=present.definition_sha256,
                    status="skipped",
                    evidence="Check absent from the head report.",
                ),
            )
        )
    return comparisons


def merge_value_runs(diff: str, base: ValueRun, head: ValueRun) -> CheckEvidence:
    """Join separately recorded value checks by ID, preserving each side's definition."""
    return CheckEvidence(
        patch_sha256=sha256(diff.encode()).hexdigest(), checks=_compare_value_runs(base, head)
    )
