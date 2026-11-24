from hashlib import sha256
import json

import pytest

from marshal_core.cli import main
from marshal_core.review_checks import CheckEvidence, compare_checks
from marshal_core.review_value_trials import TrialValueRun, merge_value_trial_runs
from marshal_core.review_values import ObservedValue, ValueRunCheck

PATCH = "trial comparison patch"


def trial(trial_id, revision, *values, definition="a" * 64):
    return TrialValueRun(
        trial_id=trial_id,
        revision=revision,
        checks=[
            ValueRunCheck(
                id=key,
                title=key,
                definition_sha256=definition,
                expected=True,
                observation=ObservedValue(value=observed),
            )
            for key, observed in values
        ],
    )


def test_independently_ordered_trials_keep_unpaired_checks_visible(tmp_path, capsys):
    base = [
        trial("t0", "base", ("target", True)),
        trial("t1", "base", ("target", True)),
        trial("base-only", "base", ("orphan", True), ("target", False), definition="b" * 64),
    ]
    head = [
        trial("head-only", "head", ("orphan", False), ("target", True)),
        trial("t1", "head", ("target", False)),
        trial("t0", "head", ("target", False)),
    ]
    patch, old_path, new_path = [
        tmp_path / name for name in ("patch.diff", "base.json", "head.json")
    ]
    patch.write_text(PATCH)
    old_path.write_text(json.dumps([item.model_dump() for item in base]))
    new_path.write_text(json.dumps([item.model_dump() for item in head]))

    assert (
        main(
            [
                "checks-value-trials",
                str(patch),
                "--base-reports",
                str(old_path),
                "--head-reports",
                str(new_path),
            ]
        )
        == 0
    )
    evidence = CheckEvidence.model_validate_json(capsys.readouterr().out)
    assert evidence.patch_sha256 == sha256(PATCH.encode()).hexdigest()
    assert evidence == merge_value_trial_runs(PATCH, base[::-1], head[::-1])
    summary = compare_checks(evidence.checks)
    assert summary["regressions"] == ["target"]
    assert summary["incomparable"] == ["orphan"]
    paired = next(row for row in evidence.checks if row.id == "target")
    assert 'Missing base report for 1 trials (first ID "head-only")' in paired.base.evidence
    assert 'Missing head report for 1 trials (first ID "base-only")' in paired.head.evidence
    assert "Observed 2 of 4 reports" in paired.head.evidence


def test_trial_reports_require_unique_ids_and_a_distinct_revision_per_side():
    with pytest.raises(ValueError, match="duplicate trial ID 't0' in head"):
        merge_value_trial_runs(
            PATCH, [trial("t0", "base")], [trial("t0", "head"), trial("t0", "head")]
        )
    with pytest.raises(ValueError, match="base trial reports must use one revision"):
        merge_value_trial_runs(
            PATCH, [trial("t0", "base"), trial("t1", "other")], [trial("t0", "head")]
        )
    with pytest.raises(ValueError, match="use distinct revisions"):
        merge_value_trial_runs(PATCH, [trial("t0", "same")], [trial("t1", "same")])


def test_unpaired_runs_never_confirm_or_replace_a_paired_definition_change():
    base = [
        trial("t0", "base", ("main", True)),
        trial("t1", "base", ("main", True)),
        trial("lost", "base", ("main", True)),
    ]
    head = [trial("t0", "head", ("main", False))]
    assert compare_checks(merge_value_trial_runs(PATCH, base, head).checks)["incomparable"] == [
        "main"
    ]

    head.append(trial("t1", "head", ("main", False), definition="b" * 64))
    output = merge_value_trial_runs(PATCH, base, head)
    assert compare_checks(output.checks)["incomparable"] == ["main"]
    assert "Check definitions differ" in output.checks[0].head.evidence
