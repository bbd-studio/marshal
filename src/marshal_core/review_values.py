"""Turn observed JSON values into patch-bound functional check evidence."""

from collections.abc import Sequence
from hashlib import sha256
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints

from marshal_core.review_checks import CheckComparison, CheckEvidence, CheckObservation


class ObservedValue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["observed"] = "observed"
    value: JsonValue


class UnavailableValue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    status: Literal["skipped", "error", "not_applicable"]
    evidence: str = Field(min_length=1)


ValueObservation = Annotated[ObservedValue | UnavailableValue, Field(discriminator="status")]


class _ValueCheckIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ValueCheck(_ValueCheckIdentity):
    """One expected JSON value and two observations of the same contract."""

    expected: JsonValue
    base: ValueObservation
    head: ValueObservation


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


class EquivalenceRunCheck(_ValueCheckIdentity):
    """A path comparison executed on one revision."""

    definition_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    paths: PathObservations


class ValueRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    revision: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    checks: list[ValueRunCheck | EquivalenceRunCheck]


def _canonical(value: JsonValue) -> str:
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _preview(encoded: str) -> str:
    if len(encoded) <= 200:
        return encoded
    return f"{encoded[:200]}… (sha256 {sha256(encoded.encode()).hexdigest()})"


_MISSING = object()


def _first_difference(reference, candidate, path=()):
    if type(reference) is not type(candidate):
        return path, reference, candidate
    if isinstance(reference, dict):
        for key in sorted(reference.keys() | candidate.keys()):
            difference = _first_difference(
                reference.get(key, _MISSING),
                candidate.get(key, _MISSING),
                (*path, key),
            )
            if difference is not None:
                return difference
    elif isinstance(reference, list):
        for index, (left, right) in enumerate(zip(reference, candidate)):
            difference = _first_difference(left, right, (*path, str(index)))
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
        return path, reference, candidate
    return None


def _difference_evidence(reference, candidate, left_label: str, right_label: str) -> str:
    path, left, right = _first_difference(reference, candidate)
    pointer = "".join("/" + part.replace("~", "~0").replace("/", "~1") for part in path)

    def preview(value):
        return "<missing>" if value is _MISSING else _preview(_canonical(value))

    return (
        f"First difference at {_preview(json.dumps(pointer))}. "
        f"{left_label} {preview(left)}. {right_label} {preview(right)}."
    )


def _observe(
    observed: ValueObservation,
    expected: JsonValue,
    expected_json: str,
    revision: str,
    definition: str,
) -> CheckObservation:
    if isinstance(observed, ObservedValue):
        encoded = _canonical(observed.value)
        if encoded == expected_json:
            status = "pass"
            evidence = f"Expected {_preview(expected_json)}. Observed {_preview(encoded)}."
        else:
            status = "fail"
            evidence = _difference_evidence(expected, observed.value, "Expected", "Observed")
    else:
        status = observed.status
        evidence = observed.evidence
    return CheckObservation(
        revision=revision,
        definition_sha256=definition,
        status=status,
        evidence=evidence,
    )


def _observe_paths(paths: PathObservations, revision: str, definition: str) -> CheckObservation:
    reference, candidate = paths.reference, paths.candidate
    if isinstance(reference, ObservedValue) and isinstance(candidate, ObservedValue):
        reference_value, candidate_value = _canonical(reference.value), _canonical(candidate.value)
        if reference_value == candidate_value:
            status = "pass"
            evidence = (
                f"Reference {_preview(reference_value)}. Candidate {_preview(candidate_value)}."
            )
        else:
            status = "fail"
            evidence = _difference_evidence(
                reference.value, candidate.value, "Reference", "Candidate"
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


def _definition(seed: str, identifier: str, expected_json: str | None = None) -> str:
    key = (
        ["json-path-equivalence-v1", seed, identifier]
        if expected_json is None
        else ["json-value-v1", seed, identifier, expected_json]
    )
    return sha256(_canonical(key).encode()).hexdigest()


def value_check_evidence(
    diff: str,
    checks: Sequence[ValueCheck | EquivalenceCheck],
    *,
    base_revision: str,
    head_revision: str,
    definition_sha256: str,
) -> CheckEvidence:
    """Compare against an expected value or compare two paths within each revision."""
    if len(definition_sha256) != 64 or any(c not in "0123456789abcdef" for c in definition_sha256):
        raise ValueError("definition_sha256 must contain 64 lowercase hexadecimal digits")
    if len({check.id for check in checks}) != len(checks):
        raise ValueError("value check IDs must be distinct")

    comparisons = []
    for check in checks:
        if isinstance(check, EquivalenceCheck):
            definition = _definition(definition_sha256, check.id)
            base = _observe_paths(check.base, base_revision, definition)
            head = _observe_paths(check.head, head_revision, definition)
        else:
            expected = _canonical(check.expected)
            definition = _definition(definition_sha256, check.id, expected)
            base = _observe(check.base, check.expected, expected, base_revision, definition)
            head = _observe(check.head, check.expected, expected, head_revision, definition)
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
        if isinstance(check, EquivalenceRunCheck):
            definition = _definition(check.definition_sha256, check.id)
            observation = _observe_paths(check.paths, report.revision, definition)
        else:
            expected = _canonical(check.expected)
            definition = _definition(check.definition_sha256, check.id, expected)
            observation = _observe(
                check.observation, check.expected, expected, report.revision, definition
            )
        entries[check.id] = check.title, observation
    return entries


def merge_value_runs(diff: str, base: ValueRun, head: ValueRun) -> CheckEvidence:
    """Join separately recorded value checks by ID, preserving each side's definition."""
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
    return CheckEvidence(patch_sha256=sha256(diff.encode()).hexdigest(), checks=comparisons)
