"""Combine independent paired functional check reports for one patch."""

from collections import Counter, defaultdict
from collections.abc import Sequence
from hashlib import sha256
import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from marshal_core.review_checks import CheckComparison, CheckEvidence


ConditionLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class RecordedCondition(BaseModel):
    """Conditions captured independently from the two sides of one check."""

    model_config = ConfigDict(extra="forbid", strict=True)

    base: ConditionLabel | None = None
    head: ConditionLabel | None = None


class RecordedConditions(BaseModel):
    """Predeclared condition vocabulary and the recorded conditions in report order."""

    model_config = ConfigDict(extra="forbid", strict=True)

    allowed: dict[str, Annotated[list[ConditionLabel], Field(min_length=1)]]
    reports: list[dict[str, RecordedCondition]]


def _repeat_check(
    trials: list[CheckComparison], report_count: int, min_confirmations: int
) -> CheckComparison:
    first = trials[0]
    definitions = {
        observation.definition_sha256
        for trial in trials
        for observation in (trial.base, trial.head)
    }
    outcomes = Counter((trial.base.status, trial.head.status) for trial in trials)
    paired = [
        trial
        for trial in trials
        if trial.base.status in {"pass", "fail", "not_applicable"}
        and trial.head.status in {"pass", "fail"}
    ]
    counts = ", ".join(f"{base}/{head} {count}" for (base, head), count in sorted(outcomes.items()))
    summary = f"Observed {len(trials)} of {report_count} reports. Base/head outcomes {counts}."
    if len(definitions) > 1:
        reason = "Check definitions differ across observations."
    elif len({(trial.base.status, trial.head.status) for trial in paired}) > 1:
        reason = "Comparable outcomes disagree."
    elif len(paired) < min_confirmations:
        reason = f"Need {min_confirmations} matching comparable outcomes. Found {len(paired)}."
    else:
        example = paired[0]
        definition = sha256(
            f"marshal-check-repeat-v1\n{min_confirmations}\n{example.base.definition_sha256}".encode()
        ).hexdigest()

        def confirmed(side):
            observation = getattr(example, side)
            stable = all(getattr(trial, side).outcome == observation.outcome for trial in paired)
            evidence = f"{summary} {observation.evidence}"
            if not stable:
                evidence += " Application outcomes differ across comparable observations."
            return observation.model_copy(
                update={
                    "definition_sha256": definition,
                    "evidence": evidence,
                    "outcome": observation.outcome if stable else None,
                }
            )

        return CheckComparison(
            id=first.id,
            title=first.title,
            base=confirmed("base"),
            head=confirmed("head"),
        )
    skipped = {"status": "skipped", "evidence": f"{summary} {reason}", "outcome": None}
    return CheckComparison(
        id=first.id,
        title=first.title,
        base=first.base.model_copy(update=skipped),
        head=first.head.model_copy(update=skipped),
    )


def _conditioned_check(comparison: CheckComparison, condition: str | None) -> CheckComparison:
    def bind(observation):
        definition = json.dumps(
            ["marshal-check-condition-v1", condition, observation.definition_sha256]
        )
        return observation.model_copy(
            update={"definition_sha256": sha256(definition.encode()).hexdigest()}
        )

    return CheckComparison(
        id=json.dumps([condition, comparison.id], ensure_ascii=False, separators=(",", ":")),
        title=f"{comparison.title} [{condition if condition is not None else 'condition unverified'}]",
        base=bind(comparison.base),
        head=bind(comparison.head),
    )


def _align_condition(
    recorded: RecordedCondition | None, allowed: set[str]
) -> tuple[str | None, str]:
    if recorded is None or recorded.base is None or recorded.head is None:
        return None, "missing base or head condition"
    if recorded.base not in allowed or recorded.head not in allowed:
        return None, "condition outside the declared vocabulary"
    if recorded.base != recorded.head:
        return None, "different base and head conditions"
    return recorded.base, ""


def merge_check_repetitions(
    diff: str,
    reports: Sequence[CheckEvidence],
    *,
    min_confirmations: int = 2,
    conditions: Sequence[str] | None = None,
    recorded_conditions: RecordedConditions | None = None,
) -> CheckEvidence:
    """Require matching paired outcomes across independent reports within each declared condition."""
    if type(min_confirmations) is not int or not 2 <= min_confirmations <= len(reports):
        raise ValueError("min_confirmations must be at least two and at most the report count")
    if recorded_conditions is not None:
        if conditions is not None:
            raise ValueError("use either declared or recorded conditions")
        if len(recorded_conditions.reports) != len(reports):
            raise ValueError("recorded conditions must have one object per check report")
    if conditions is None:
        labels = [None] * len(reports)
    else:
        if (
            not isinstance(conditions, Sequence)
            or isinstance(conditions, (str, bytes))
            or len(conditions) != len(reports)
            or any(not isinstance(label, str) or not label.strip() for label in conditions)
        ):
            raise ValueError("conditions must provide one non-empty label per check report")
        labels = [label.strip() for label in conditions]
    digest = sha256(diff.encode()).hexdigest()
    if any(report.patch_sha256 != digest for report in reports):
        raise ValueError("a check report refers to a different patch")
    revisions = {
        (check.base.revision, check.head.revision) for report in reports for check in report.checks
    }
    if len(revisions) > 1 or any(base == head for base, head in revisions):
        raise ValueError("check reports must use the same distinct base and head revisions")

    report_counts = Counter(labels)
    grouped: dict[tuple[str | None, str], list[CheckComparison]] = defaultdict(list)
    unverified: dict[str, Counter[str]] = defaultdict(Counter)
    allowed = (
        {key: set(values) for key, values in recorded_conditions.allowed.items()}
        if recorded_conditions
        else {}
    )
    for index, report in enumerate(reports):
        actual = recorded_conditions.reports[index] if recorded_conditions else {}
        seen = set()
        for check in report.checks:
            if check.id in seen:
                raise ValueError(f"duplicate check ID {check.id!r} in one report")
            seen.add(check.id)
            label = labels[index]
            if recorded_conditions is not None:
                label, reason = _align_condition(actual.get(check.id), allowed.get(check.id, set()))
                if reason:
                    unverified[check.id][reason] += 1
            grouped[label, check.id].append(check)
        if missing := actual.keys() - seen:
            raise ValueError(f"recorded conditions refer to absent checks {sorted(missing)!r}")

    comparisons = []
    for label, identifier in sorted(grouped, key=lambda key: (key[0] or "", key[1])):
        trials = grouped[label, identifier]
        if recorded_conditions is not None and label is None:
            first = trials[0]
            reasons = ", ".join(
                f"{reason} ({count})" for reason, count in sorted(unverified[identifier].items())
            )
            evidence = f"Condition could not be verified in {len(trials)} reports. {reasons}."
            skipped = {"status": "skipped", "evidence": evidence, "outcome": None}
            comparison = CheckComparison(
                id=first.id,
                title=first.title,
                base=first.base.model_copy(update=skipped),
                head=first.head.model_copy(update=skipped),
            )
        else:
            report_count = len(trials) if recorded_conditions is not None else report_counts[label]
            comparison = _repeat_check(trials, report_count, min_confirmations)
        comparisons.append(
            _conditioned_check(comparison, label)
            if label is not None or recorded_conditions is not None
            else comparison
        )
    return CheckEvidence(patch_sha256=digest, checks=comparisons)
