"""Build a review's local checks and model observations from one fixture file."""

from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from marshal_core.review_api import ReviewObservation, ReviewObservations
from marshal_core.review_checks import CheckEvidence, compare_checks
from marshal_core.review_values import (
    EquivalenceCheck,
    ExceptionCheck,
    NumericRelationCheck,
    PathObservations,
    RaisedValue,
    UnavailableValue,
    ValueCheck,
    ValueObservation,
    value_check_evidence,
)


class ValueFixture(BaseModel):
    """Recorded input and the typed check for that input."""

    model_config = ConfigDict(extra="forbid", strict=True)

    input: JsonValue
    check: ValueCheck | ExceptionCheck | EquivalenceCheck | NumericRelationCheck
    paths: list[str] = Field(default_factory=list)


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
    if isinstance(observation, RaisedValue):
        return {
            "status": observation.status,
            **observation.model_dump(exclude={"status"}, exclude_none=True),
        }
    return observation.model_dump()


def build_value_fixture_evidence(
    diff: str, fixtures: ValueFixtureSet,
) -> tuple[CheckEvidence, ReviewObservations | None]:
    """Evaluate one source of outcomes and link its usable rows for model review."""
    if sha256(diff.encode()).hexdigest() != fixtures.patch_sha256:
        raise ValueError("the value fixtures refer to a different patch")
    evidence = value_check_evidence(
        diff, [fixture.check for fixture in fixtures.fixtures],
        base_revision=fixtures.base_revision, head_revision=fixtures.head_revision,
        definition_sha256=fixtures.definition_sha256,
    )
    incomparable = set(compare_checks(evidence.checks)["incomparable"])
    rows = [
        ReviewObservation(
            input=fixture.input, paths=fixture.paths, check_id=fixture.check.id,
            base=_observed_payload(fixture.check.base), head=_observed_payload(fixture.check.head),
        )
        for fixture in fixtures.fixtures
        if fixture.check.id not in incomparable
    ]
    observations = ReviewObservations(
        patch_sha256=evidence.patch_sha256, base_revision=fixtures.base_revision,
        head_revision=fixtures.head_revision, observations=rows,
    ) if rows else None
    return evidence, observations
