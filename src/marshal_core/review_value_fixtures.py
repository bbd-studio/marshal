"""Build a review's local checks and model observations from one fixture file."""

from hashlib import sha256
import json
from typing import Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_serializer, model_validator

from marshal_core.review_api import ReviewObservation, ReviewObservations
from marshal_core.review_checks import CheckEvidence, compare_checks
from marshal_core.review_values import (
    EquivalenceCheck,
    ExceptionCheck,
    NumericRelationCheck,
    PathObservations,
    RaisedValue,
    TimedOutValue,
    UnavailableValue,
    ValueCheck,
    ValueObservation,
    value_check_evidence,
)


class FixtureVerification(BaseModel):
    """A planning target and the outcome that verifies it."""

    model_config = ConfigDict(extra="forbid", strict=True)

    priority_case: int = Field(ge=0)
    when: Literal["fixed", "regression", "head_pass", "base_pass", "newly_applicable_failure"]


class FixtureFeedback(TypedDict):
    input: dict[str, JsonValue]
    verified: list[int]
    retry: NotRequired[list[int]]


class ValueFixture(BaseModel):
    """Recorded input and the typed check for that input."""

    model_config = ConfigDict(extra="forbid", strict=True)

    input: JsonValue
    check: ValueCheck | ExceptionCheck | EquivalenceCheck | NumericRelationCheck
    paths: list[str] = Field(default_factory=list)
    head_line: int | None = Field(default=None, gt=0)
    verify: FixtureVerification | None = None
    environment: dict[str, JsonValue] | None = None
    impact: Literal["startup_blocked", "workflow_blocked", "data_loss", "wrong_result"] | None = None
    base_details: dict[str, JsonValue] | None = None
    head_details: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def validate_head_line(self):
        if self.head_line is not None and len(self.paths) != 1:
            raise ValueError("a fixture head_line requires exactly one path")
        return self

    @model_serializer(mode="wrap")
    def omit_unused_recorded_details(self, handler):
        row = handler(self)
        for field in ("base_details", "head_details"):
            if getattr(self, field) is None:
                row.pop(field, None)
        return row


class ValueFixtureSet(BaseModel):
    """Fixtures run against both sides of the same patch."""

    model_config = ConfigDict(extra="forbid", strict=True)

    patch_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    base_revision: str = Field(min_length=1, pattern=r"^\S+$")
    head_revision: str = Field(min_length=1, pattern=r"^\S+$")
    definition_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    fixtures: list[ValueFixture] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_revisions(self):
        if self.base_revision == self.head_revision:
            raise ValueError("fixtures require distinct base and head revisions")
        return self


def _observed_payload(observation: ValueObservation | PathObservations) -> JsonValue:
    if isinstance(observation, PathObservations):
        return {
            "reference": _observed_payload(observation.reference),
            "candidate": _observed_payload(observation.candidate),
        }
    if isinstance(observation, UnavailableValue):
        return {"status": observation.status}
    if isinstance(observation, TimedOutValue):
        return observation.model_dump(exclude_none=True)
    if isinstance(observation, RaisedValue):
        return {
            "status": observation.status,
            **observation.model_dump(exclude={"status"}, exclude_none=True),
        }
    return observation.model_dump()


def _evaluate_fixture_checks(diff: str, fixtures: ValueFixtureSet) -> CheckEvidence:
    if sha256(diff.encode()).hexdigest() != fixtures.patch_sha256:
        raise ValueError("the value fixtures refer to a different patch")
    return value_check_evidence(
        diff, [fixture.check for fixture in fixtures.fixtures],
        base_revision=fixtures.base_revision, head_revision=fixtures.head_revision,
        definition_sha256=fixtures.definition_sha256,
    )


def _fixture_contract(check) -> dict[str, JsonValue]:
    rules = check.model_dump(mode="json", exclude={"id", "title", "base", "head"}, exclude_defaults=True)
    if isinstance(check, EquivalenceCheck):
        return {"path_equivalence": True, **rules}
    return rules


def build_value_fixture_feedback(diff: str, fixtures: ValueFixtureSet) -> list[FixtureFeedback]:
    """Record tried inputs and verify only claims supported by comparable checks."""
    checks = _evaluate_fixture_checks(diff, fixtures)
    comparisons = compare_checks(checks.checks)["comparisons"]
    cases: dict[str, tuple[dict[str, JsonValue], set[int]]] = {}
    incomplete: dict[str, set[int]] = {}
    completed: dict[str, set[int]] = {}
    for fixture, comparison in zip(fixtures.fixtures, comparisons, strict=True):
        comparable = comparison["status"] != "incomparable"
        if not isinstance(fixture.input, dict):
            if comparable:
                raise ValueError("fixture feedback requires object inputs")
            continue
        key = json.dumps(fixture.input, sort_keys=True, allow_nan=False)
        claim = fixture.verify
        if not comparable:
            if claim is not None and any(
                comparison[side]["status"] in {"error", "skipped"} for side in ("base", "head")
            ):
                incomplete.setdefault(key, set()).add(claim.priority_case)
            continue
        _, verified = cases.setdefault(key, (fixture.input, set()))
        if claim is None:
            continue
        completed.setdefault(key, set()).add(claim.priority_case)
        observed = {
            "head_pass": comparison["head"]["status"] == "pass",
            "base_pass": comparison["base"]["status"] == "pass",
        }.get(claim.when, comparison["status"] == claim.when)
        if observed:
            verified.add(claim.priority_case)
    feedback: list[FixtureFeedback] = []
    for key, (inputs, verified) in cases.items():
        row: FixtureFeedback = {"input": inputs, "verified": sorted(verified)}
        unresolved = incomplete.get(key, set()) - completed.get(key, set())
        if unresolved:
            row["retry"] = sorted(unresolved)
        feedback.append(row)
    return feedback


def build_value_fixture_evidence(
    diff: str, fixtures: ValueFixtureSet,
) -> tuple[CheckEvidence, ReviewObservations | None]:
    """Evaluate one source of outcomes and link its usable rows for model review."""
    evidence = _evaluate_fixture_checks(diff, fixtures)
    incomparable = set(compare_checks(evidence.checks)["incomparable"])
    rows = [
        ReviewObservation(
            input=fixture.input, paths=fixture.paths, head_line=fixture.head_line,
            check_id=fixture.check.id, environment=fixture.environment,
            impact=fixture.impact,
            base=_observed_payload(fixture.check.base), head=_observed_payload(fixture.check.head),
            contract=_fixture_contract(fixture.check),
            recorded_details={
                side: details for side, details in (("base", fixture.base_details), ("head", fixture.head_details))
                if details is not None
            } or None,
        )
        for fixture in fixtures.fixtures
        if fixture.check.id not in incomparable
    ]
    observations = ReviewObservations(
        patch_sha256=evidence.patch_sha256, base_revision=fixtures.base_revision,
        head_revision=fixtures.head_revision, observations=rows,
    ) if rows else None
    return evidence, observations
