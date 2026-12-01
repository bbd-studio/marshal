"""Record functional check evidence from base and head."""

from collections.abc import Sequence
from hashlib import sha256
import json
from typing import Annotated, Literal
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field, model_serializer


class ReturnedOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["returned"] = "returned"


class RaisedOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    kind: Literal["raised"] = "raised"
    exception_type: str = Field(min_length=1)


class TimedOutOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["timed_out"] = "timed_out"
    deadline_ms: int = Field(gt=0)


ApplicationOutcome = Annotated[ReturnedOutcome | RaisedOutcome | TimedOutOutcome, Field(discriminator="kind")]


class CheckObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    revision: str = Field(min_length=1)
    definition_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["pass", "fail", "skipped", "error", "not_applicable"]
    evidence: str = Field(min_length=1)
    outcome: ApplicationOutcome | None = None

    @model_serializer(mode="wrap")
    def omit_unknown_outcome(self, handler):
        data = handler(self)
        if self.outcome is None:
            data.pop("outcome", None)
        return data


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


class JUnitBaseNotApplicable(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    classname: str = ""
    name: str = Field(min_length=1)
    reason: str = Field(min_length=1)


def combine_check_evidence(diff: str, reports: Sequence[CheckEvidence]) -> CheckEvidence:
    """Combine independent check sources for one patch and revision pair."""
    digest = sha256(diff.encode()).hexdigest()
    checks: dict[str, CheckComparison] = {}
    revisions: tuple[str, str] | None = None
    for report in reports:
        if report.patch_sha256 != digest:
            raise ValueError("the check evidence refers to a different patch")
        for check in report.checks:
            pair = check.base.revision, check.head.revision
            if pair[0] == pair[1] or (revisions is not None and revisions != pair):
                raise ValueError("combined check evidence must use the same distinct base and head revisions")
            revisions = pair
            if check.id in checks and checks[check.id] != check:
                raise ValueError(f"conflicting combined check ID {check.id!r}")
            checks.setdefault(check.id, check)
    return CheckEvidence(patch_sha256=digest, checks=list(checks.values()))


def compare_checks(comparisons: list[CheckComparison]) -> dict:
    """Identity covers the check and its inputs, toolchain and configuration."""
    if len({check.id for check in comparisons}) != len(comparisons):
        raise ValueError("check comparison IDs must be distinct")
    results = []
    persistent_failures = []
    outcome_changes = []
    for check in comparisons:
        base, head = check.base, check.head
        status = "unchanged"
        if (base.revision == head.revision
                or base.definition_sha256 != head.definition_sha256
                or (isinstance(base.outcome, TimedOutOutcome) and isinstance(head.outcome, TimedOutOutcome)
                    and base.outcome.deadline_ms != head.outcome.deadline_ms)):
            status = "incomparable"
        elif base.status == "not_applicable" and head.status in {"pass", "fail"}:
            status = "newly_applicable_pass" if head.status == "pass" else "newly_applicable_failure"
        elif {base.status, head.status} & {"error", "skipped", "not_applicable"}:
            status = "incomparable"
        elif base.status == "pass" and head.status == "fail":
            status = "regression"
        elif base.status == "fail" and head.status == "pass":
            status = "fixed"
        elif base.status == "fail" and head.status == "fail":
            persistent_failures.append(check.id)
        if (
            status not in {"incomparable", "newly_applicable_failure", "newly_applicable_pass"}
            and base.outcome is not None
            and head.outcome is not None
            and base.outcome != head.outcome
        ):
            outcome_changes.append(check.id)
        results.append({**check.model_dump(), "status": status})
    return {
        "comparisons": results,
        "regressions": [result["id"] for result in results if result["status"] == "regression"],
        "newly_applicable_failures": [result["id"] for result in results
                                      if result["status"] == "newly_applicable_failure"],
        "persistent_failures": persistent_failures,
        "outcome_changes": outcome_changes,
        "incomparable": [result["id"] for result in results if result["status"] == "incomparable"],
    }


def _xml_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _junit_cases(report: bytes) -> dict[tuple[str, str], tuple[str, str]]:
    try:
        root = ElementTree.fromstring(report)
    except ElementTree.ParseError as error:
        raise ValueError("invalid JUnit XML") from error
    if _xml_name(root.tag) not in {"testsuites", "testsuite"}:
        raise ValueError("expected a JUnit testsuites or testsuite root")
    results = {}
    for element in root.iter():
        if _xml_name(element.tag) != "testcase":
            continue
        name = element.get("name", "").strip()
        classname = element.get("classname", "").strip()
        if not name:
            raise ValueError("JUnit test cases need a name")
        identity = (classname, name)
        if identity in results:
            raise ValueError(f"duplicate JUnit test case {classname}::{name}")
        children = {_xml_name(child.tag): child for child in element}
        outcome, status = next(((kind, status) for kind, status in (
            ("error", "error"), ("failure", "fail"), ("skipped", "skipped"),
        ) if kind in children), (None, "pass"))
        message = children[outcome].get("message", "").strip()[:400] if outcome else ""
        results[identity] = (status, message)
    return results


def junit_check_evidence(
    diff: str, base_report: bytes, head_report: bytes, *, base_revision: str,
    head_revision: str, definition_sha256: str,
    base_not_applicable: Sequence[JUnitBaseNotApplicable] = (),
) -> CheckEvidence:
    """Pair reports from the same test definitions and environment."""
    base, head = _junit_cases(base_report), _junit_cases(head_report)
    base_digest, head_digest = (sha256(report).hexdigest() for report in (base_report, head_report))
    explanations = {}
    for item in base_not_applicable:
        identity = (item.classname, item.name)
        if identity in explanations:
            raise ValueError(f"duplicate base applicability declaration for {identity}")
        if identity not in head:
            raise ValueError(f"base applicability declaration refers to a missing head test {identity}")
        if identity in base and base[identity][0] != "skipped":
            raise ValueError(f"base applicability declaration contradicts the base report for {identity}")
        explanations[identity] = item.reason

    def observation(identity, cases, revision, digest, *, reason=None):
        status, message = cases.get(identity, ("skipped", "test case absent from report"))
        evidence = f"JUnit report sha256 {digest}. Status {status}."
        if message:
            evidence = f"{evidence} {message}"
        if reason is not None:
            status = "not_applicable"
            evidence = f"{evidence} Base applicability declaration: {reason}"
        return CheckObservation(revision=revision, definition_sha256=definition_sha256,
                                status=status, evidence=evidence)

    checks = [CheckComparison(
        id=json.dumps(identity, ensure_ascii=False, separators=(",", ":")),
        title="::".join(part for part in identity if part),
        base=observation(identity, base, base_revision, base_digest,
                         reason=explanations.get(identity)),
        head=observation(identity, head, head_revision, head_digest),
    ) for identity in sorted(base.keys() | head.keys())]
    return CheckEvidence(patch_sha256=sha256(diff.encode()).hexdigest(), checks=checks)


def junit_review_evidence(evidence: CheckEvidence, repository: str):
    """Link comparable JUnit verdict changes to the review context."""
    from marshal_core.review_api import ReviewEvidenceBundle, ReviewObservation

    changes = []
    control = None
    for row in compare_checks(evidence.checks)["comparisons"]:
        if row["status"] == "incomparable":
            continue
        before, after = row["base"], row["head"]
        classname, name = json.loads(row["id"])
        before_value = {"status": before["status"]}
        after_value = {"status": after["status"]}
        details = {"base": {"diagnostic": before["evidence"]}, "head": {"diagnostic": after["evidence"]}}
        if before["status"] == after["status"] == "fail":
            before_value.update(details["base"])
            after_value.update(details["head"])
            details = None
        observation = ReviewObservation(
            input={"classname": classname, "test": name}, check_id=row["id"],
            base=before_value, head=after_value, recorded_details=details,
        )
        if row["status"] != "unchanged" or before["status"] == "fail":
            changes.append(observation)
        elif control is None:
            control = observation
    observations = changes or ([control] if control is not None else [])
    if not observations:
        raise ValueError("a JUnit review bundle requires at least one comparable check")
    sample = evidence.checks[0]
    return ReviewEvidenceBundle(
        repository=repository, patch_sha256=evidence.patch_sha256,
        base_revision=sample.base.revision, head_revision=sample.head.revision,
        checks=evidence.checks, observations=observations,
    )
