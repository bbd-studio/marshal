"""Reconcile independent base and head value reports by trial identity."""

from collections import defaultdict
from collections.abc import Sequence
from hashlib import sha256
import json
from typing import Annotated

from pydantic import StringConstraints

from marshal_core.review_check_repeats import merge_check_repetitions
from marshal_core.review_checks import CheckComparison, CheckEvidence, CheckObservation
from marshal_core.review_values import ValueRun, _compare_value_runs


class TrialValueRun(ValueRun):
    """One revision's observation of a trial from the shared execution manifest."""

    trial_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _index_runs(
    runs: Sequence[TrialValueRun], side: str
) -> tuple[ValueRun, dict[str, TrialValueRun]]:
    revisions = {run.revision for run in runs}
    if len(revisions) != 1:
        raise ValueError(f"{side} trial reports must use one revision")
    by_trial = {}
    for run in runs:
        if run.trial_id in by_trial:
            raise ValueError(f"duplicate trial ID {run.trial_id!r} in {side} reports")
        by_trial[run.trial_id] = run
    return ValueRun(revision=revisions.pop(), checks=[]), by_trial


def _note_missing(
    observation: CheckObservation, missing: Sequence[str], side: str
) -> CheckObservation:
    if not missing:
        return observation
    first = json.dumps(missing[0], ensure_ascii=False)
    note = f"Missing {side} report for {len(missing)} trials (first ID {first})."
    return observation.model_copy(update={"evidence": f"{observation.evidence} {note}"})


def merge_value_trial_runs(
    diff: str,
    base: Sequence[TrialValueRun],
    head: Sequence[TrialValueRun],
    *,
    min_confirmations: int = 2,
) -> CheckEvidence:
    """Join by trial ID and check ID, then confirm repeated paired observations."""
    absent_base, before = _index_runs(base, "base")
    absent_head, after = _index_runs(head, "head")
    if absent_base.revision == absent_head.revision:
        raise ValueError("base and head trial reports must use distinct revisions")

    digest = sha256(diff.encode()).hexdigest()
    reports = []
    missing_base: dict[str, list[str]] = defaultdict(list)
    missing_head: dict[str, list[str]] = defaultdict(list)
    unpaired: dict[str, CheckComparison] = {}
    for identifier in sorted(before.keys() | after.keys()):
        old, new = before.get(identifier), after.get(identifier)
        comparisons = _compare_value_runs(old or absent_base, new or absent_head)
        if old is None or new is None:
            for check in comparisons:
                unpaired.setdefault(check.id, check)
                missing = missing_base if old is None else missing_head
                missing[check.id].append(identifier)
            comparisons = []
        reports.append(CheckEvidence(patch_sha256=digest, checks=comparisons))

    evidence = merge_check_repetitions(diff, reports, min_confirmations=min_confirmations)
    by_check = {**unpaired, **{check.id: check for check in evidence.checks}}
    return evidence.model_copy(
        update={
            "checks": [
                check.model_copy(
                    update={
                        "base": _note_missing(check.base, missing_base[identifier], "base"),
                        "head": _note_missing(check.head, missing_head[identifier], "head"),
                    }
                )
                for identifier, check in sorted(by_check.items())
            ]
        }
    )
