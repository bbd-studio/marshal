"""Combine independent paired functional check reports for one patch."""

from collections import Counter, defaultdict
from collections.abc import Sequence
from hashlib import sha256

from marshal_core.review_checks import CheckComparison, CheckEvidence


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
        return CheckComparison(
            id=first.id,
            title=first.title,
            base=example.base.model_copy(
                update={
                    "definition_sha256": definition,
                    "evidence": f"{summary} {example.base.evidence}",
                }
            ),
            head=example.head.model_copy(
                update={
                    "definition_sha256": definition,
                    "evidence": f"{summary} {example.head.evidence}",
                }
            ),
        )
    return CheckComparison(
        id=first.id,
        title=first.title,
        base=first.base.model_copy(update={"status": "skipped", "evidence": f"{summary} {reason}"}),
        head=first.head.model_copy(update={"status": "skipped", "evidence": f"{summary} {reason}"}),
    )


def merge_check_repetitions(
    diff: str, reports: Sequence[CheckEvidence], *, min_confirmations: int = 2
) -> CheckEvidence:
    """Require matching paired outcomes from independent reports for one patch."""
    if type(min_confirmations) is not int or not 2 <= min_confirmations <= len(reports):
        raise ValueError("min_confirmations must be at least two and at most the report count")
    digest = sha256(diff.encode()).hexdigest()
    if any(report.patch_sha256 != digest for report in reports):
        raise ValueError("a check report refers to a different patch")
    revisions = {
        (check.base.revision, check.head.revision) for report in reports for check in report.checks
    }
    if len(revisions) > 1 or any(base == head for base, head in revisions):
        raise ValueError("check reports must use the same distinct base and head revisions")

    grouped: dict[str, list[CheckComparison]] = defaultdict(list)
    for report in reports:
        seen = set()
        for check in report.checks:
            if check.id in seen:
                raise ValueError(f"duplicate check ID {check.id!r} in one report")
            seen.add(check.id)
            grouped[check.id].append(check)

    return CheckEvidence(
        patch_sha256=digest,
        checks=[
            _repeat_check(grouped[identifier], len(reports), min_confirmations)
            for identifier in sorted(grouped)
        ],
    )
