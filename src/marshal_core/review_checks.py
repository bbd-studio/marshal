"""Record regression evidence from the same check on base and head."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CheckObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    revision: str = Field(min_length=1)
    definition_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["pass", "fail", "skipped", "error"]
    evidence: str = Field(min_length=1)


class CheckComparison(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    base: CheckObservation
    head: CheckObservation


class CheckEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    patch_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    checks: list[CheckComparison]


def compare_checks(comparisons: list[CheckComparison]) -> dict:
    """Identity covers the check and its inputs, toolchain and configuration."""
    if len({check.id for check in comparisons}) != len(comparisons):
        raise ValueError("check comparison IDs must be distinct")
    results = []
    for check in comparisons:
        base, head = check.base, check.head
        status = "unchanged"
        if (base.revision == head.revision
                or base.definition_sha256 != head.definition_sha256
                or {base.status, head.status} & {"error", "skipped"}):
            status = "incomparable"
        elif base.status == "pass" and head.status == "fail":
            status = "regression"
        elif base.status == "fail" and head.status == "pass":
            status = "fixed"
        results.append({**check.model_dump(), "status": status})
    return {
        "comparisons": results,
        "regressions": [result["id"] for result in results if result["status"] == "regression"],
        "incomparable": [result["id"] for result in results if result["status"] == "incomparable"],
    }
