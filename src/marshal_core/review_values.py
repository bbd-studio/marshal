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


class ValueCheck(BaseModel):
    """One expected JSON value and two observations of the same contract."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    expected: JsonValue
    base: ValueObservation
    head: ValueObservation


def _canonical(value: JsonValue) -> str:
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _preview(encoded: str) -> str:
    if len(encoded) <= 200:
        return encoded
    return f"{encoded[:200]}… (sha256 {sha256(encoded.encode()).hexdigest()})"


def _observe(
    observed: ValueObservation,
    expected: str,
    revision: str,
    definition: str,
) -> CheckObservation:
    if isinstance(observed, ObservedValue):
        encoded = _canonical(observed.value)
        status = "pass" if encoded == expected else "fail"
        evidence = f"Expected {_preview(expected)}. Observed {_preview(encoded)}."
    else:
        status = observed.status
        evidence = observed.evidence
    return CheckObservation(
        revision=revision,
        definition_sha256=definition,
        status=status,
        evidence=evidence,
    )


def value_check_evidence(
    diff: str,
    checks: Sequence[ValueCheck],
    *,
    base_revision: str,
    head_revision: str,
    definition_sha256: str,
) -> CheckEvidence:
    """Compare both observations to each check's declared expected value."""
    if len(definition_sha256) != 64 or any(c not in "0123456789abcdef" for c in definition_sha256):
        raise ValueError("definition_sha256 must contain 64 lowercase hexadecimal digits")
    if len({check.id for check in checks}) != len(checks):
        raise ValueError("value check IDs must be distinct")

    comparisons = []
    for check in checks:
        expected = _canonical(check.expected)
        definition = sha256(
            _canonical(["json-value-v1", definition_sha256, check.id, expected]).encode()
        ).hexdigest()
        comparisons.append(
            CheckComparison(
                id=check.id,
                title=check.title,
                base=_observe(check.base, expected, base_revision, definition),
                head=_observe(check.head, expected, head_revision, definition),
            )
        )
    return CheckEvidence(patch_sha256=sha256(diff.encode()).hexdigest(), checks=comparisons)
