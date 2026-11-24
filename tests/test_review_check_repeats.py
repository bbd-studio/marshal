from hashlib import sha256
import json

import pytest

from marshal_core.cli import main
from marshal_core.review_check_repeats import merge_check_repetitions
from marshal_core.review_checks import (
    CheckComparison,
    CheckEvidence,
    CheckObservation,
    RaisedOutcome,
    ReturnedOutcome,
    compare_checks,
)

PATCH = "patched text"
DIGEST = sha256(PATCH.encode()).hexdigest()


def check(name, base, head, *, definition="a" * 64, revisions=("base", "head")):
    def observation(side, status):
        return CheckObservation(
            revision=revisions[side],
            definition_sha256=definition,
            status=status,
            evidence=f"Trial observed {status}.",
        )

    return CheckComparison(
        id=name, title=name, base=observation(0, base), head=observation(1, head)
    )


def report(*checks, digest=DIGEST):
    return CheckEvidence(patch_sha256=digest, checks=list(checks))


def test_repeats_confirm_only_matching_paired_observations(tmp_path, capsys):
    file = tmp_path / "change.diff"
    file.write_text(PATCH)
    paths = []
    reports = [
        report(check("real", "pass", "error"), check("flaky", "pass", "fail")),
        report(check("real", "pass", "fail"), check("flaky", "pass", "pass")),
        report(check("real", "pass", "fail"), check("flaky", "pass", "fail")),
    ]
    for index, item in enumerate(reports):
        path = tmp_path / f"trial-{index}.json"
        path.write_text(item.model_dump_json())
        paths.append(str(path))

    assert main(["checks-repeat", str(file), *paths]) == 0
    joined = CheckEvidence.model_validate_json(capsys.readouterr().out)
    assert joined == merge_check_repetitions(PATCH, reports)
    summary = compare_checks(joined.checks)
    assert summary["regressions"] == ["real"]
    assert summary["incomparable"] == ["flaky"]
    assert "Comparable outcomes disagree" in joined.checks[0].head.evidence
    assert "pass/error 1, pass/fail 2" in joined.checks[1].head.evidence
    assert joined.checks[1].head.definition_sha256 != reports[1].checks[0].head.definition_sha256
    assert main(["checks-repeat", str(file), paths[0], paths[0]]) == 1
    assert "distinct" in json.loads(capsys.readouterr().out)["error"]


def test_missing_trials_and_changed_definitions_remain_incomparable():
    a = check("mixed", "pass", "fail")
    b = check("mixed", "pass", "fail", definition="b" * 64)
    single = check("once", "pass", "fail")
    joined = merge_check_repetitions(PATCH, [report(a, single), report(a), report(b)])
    assert compare_checks(joined.checks)["incomparable"] == ["mixed", "once"]
    assert "definitions differ" in joined.checks[0].head.evidence
    assert "Observed 1 of 3" in joined.checks[1].head.evidence

    # The two sides must be present in the same report.
    incomplete = merge_check_repetitions(
        PATCH, [report(check("same", "pass", "error")), report(check("same", "error", "fail"))]
    )
    assert compare_checks(incomplete.checks)["incomparable"] == ["same"]
    assert "Found 0" in incomplete.checks[0].head.evidence


def test_repeats_support_fixes_and_new_capabilities():
    a = check("fix", "fail", "pass")
    b = check("new", "not_applicable", "fail")
    stable = merge_check_repetitions(PATCH, [report(a, b), report(a, b), report()])
    summary = compare_checks(stable.checks)
    assert summary["comparisons"][0]["status"] == "fixed"
    assert summary["newly_applicable_failures"] == ["new"]

    different = check("new", "not_applicable", "pass")
    mixed = merge_check_repetitions(PATCH, [report(b), report(b), report(different)])
    assert compare_checks(mixed.checks)["incomparable"] == ["new"]


def test_repeated_persistent_failures_need_matching_comparable_outcomes():
    one = report(
        check("persistent", "fail", "fail"),
        check("intermittent", "fail", "fail"),
        check("single", "fail", "fail"),
    )
    two = report(
        check("persistent", "fail", "fail"),
        check("intermittent", "pass", "fail"),
        check("single", "fail", "error"),
    )
    result = compare_checks(merge_check_repetitions(PATCH, [one, two]).checks)
    assert result["persistent_failures"] == ["persistent"]
    assert result["regressions"] == []
    assert result["incomparable"] == ["intermittent", "single"]


def test_repeat_summary_preserves_only_stable_application_outcomes():
    def with_outcome(name, head):
        pair = check(name, "fail", "fail")
        pair.base.outcome = ReturnedOutcome()
        pair.head.outcome = head
        return pair

    raised = RaisedOutcome(exception_type="ValueError")
    one = report(with_outcome("stable", raised), with_outcome("type-changes", raised))
    two = report(
        with_outcome("stable", raised),
        with_outcome("type-changes", RaisedOutcome(exception_type="TypeError")),
    )
    joined = merge_check_repetitions(PATCH, [one, two])
    result = compare_checks(joined.checks)
    assert result["outcome_changes"] == ["stable"]
    assert result["persistent_failures"] == ["stable", "type-changes"]
    changing = joined.checks[1].head
    assert changing.outcome is None
    assert "Application outcomes differ" in changing.evidence
    assert "outcome" not in changing.model_dump()


def test_repeats_validate_provenance_and_count():
    a = check("x", "pass", "pass")
    with pytest.raises(ValueError, match="report count"):
        merge_check_repetitions(PATCH, [report(a)])
    with pytest.raises(ValueError, match="different patch"):
        merge_check_repetitions(PATCH, [report(a), report(a, digest="a" * 64)])
    with pytest.raises(ValueError, match="distinct base and head revisions"):
        merge_check_repetitions(
            PATCH, [report(a), report(check("x", "pass", "fail", revisions=("base", "next")))]
        )
    with pytest.raises(ValueError, match="duplicate check ID"):
        merge_check_repetitions(PATCH, [report(a, a), report(a)])


def test_conditions_detect_regression_only_in_the_reproduced_condition(tmp_path, capsys):
    outcome = [
        report(check("same", "pass", "fail")),
        report(check("same", "pass", "pass")),
        report(check("same", "pass", "fail")),
        report(check("same", "pass", "pass")),
        report(check("same", "pass", "fail")),
    ]
    labels = ["delayed", "normal", "delayed", "normal", "once"]
    diff = tmp_path / "sample.diff"
    diff.write_text(PATCH)
    conditions = tmp_path / "conditions.json"
    conditions.write_text(json.dumps(labels))
    paths = []
    for i, item in enumerate(outcome):
        path = tmp_path / f"{i}.json"
        path.write_text(item.model_dump_json())
        paths.append(str(path))

    assert main(["checks-repeat", str(diff), *paths, "--conditions", str(conditions)]) == 0
    joined = CheckEvidence.model_validate_json(capsys.readouterr().out)
    assert joined == merge_check_repetitions(PATCH, outcome, conditions=labels)
    result = compare_checks(joined.checks)
    assert [json.loads(identifier) for identifier in result["regressions"]] == [["delayed", "same"]]
    assert [json.loads(identifier) for identifier in result["incomparable"]] == [["once", "same"]]
    assert joined.checks[0].head.definition_sha256 != joined.checks[1].head.definition_sha256
    assert "delayed" in joined.checks[0].title


def test_conditions_preserve_disagreement_and_definition_checks_within_each_group():
    a = check("changed", "pass", "fail")
    b = check("changed", "pass", "fail", definition="b" * 64)
    f = check("flaky", "pass", "fail")
    good = check("flaky", "pass", "pass")
    reports = [report(a, f), report(b, f), report(a, good)]
    result = compare_checks(merge_check_repetitions(PATCH, reports, conditions=["same"] * 3).checks)
    assert len(result["incomparable"]) == 2
    assert not result["regressions"]
    assert "definitions differ" in result["comparisons"][0]["head"]["evidence"]
    assert "outcomes disagree" in result["comparisons"][1]["head"]["evidence"]
    for invalid in (["only one"], ["ok", " ", "ok"], "abc", ["ok", None, "ok"]):
        with pytest.raises(ValueError, match="one non-empty label per check report"):
            merge_check_repetitions(PATCH, reports, conditions=invalid)


def test_recorded_conditions_align_each_check_independently(tmp_path, capsys):
    from marshal_core.review_check_repeats import RecordedConditions

    defect = check("defect", "pass", "fail")
    control = check("control", "pass", "fail")
    reports = [report(defect, control), report(defect, control), report(defect, control)]
    metadata = {
        "allowed": {"defect": ["late", "early"], "control": ["on", "off"]},
        "reports": [
            {"defect": {"base": "late", "head": "late"}, "control": {"base": "on", "head": "off"}},
            {"defect": {"base": "late", "head": "late"}, "control": {"base": "on", "head": "off"}},
            {
                "defect": {"base": "early", "head": "late"},
                "control": {"base": "on", "head": "invalid"},
            },
        ],
    }
    patch_file = tmp_path / "change.diff"
    patch_file.write_text(PATCH)
    metadata_file = tmp_path / "conditions.json"
    metadata_file.write_text(json.dumps(metadata))
    paths = []
    for index, item in enumerate(reports):
        path = tmp_path / f"{index}.json"
        path.write_text(item.model_dump_json())
        paths.append(str(path))
    assert (
        main(
            ["checks-repeat", str(patch_file), *paths, "--recorded-conditions", str(metadata_file)]
        )
        == 0
    )
    joined = CheckEvidence.model_validate_json(capsys.readouterr().out)
    assert joined == merge_check_repetitions(
        PATCH, reports, recorded_conditions=RecordedConditions.model_validate(metadata)
    )
    result = compare_checks(joined.checks)
    assert [json.loads(identifier) for identifier in result["regressions"]] == [["late", "defect"]]
    assert [json.loads(identifier) for identifier in result["incomparable"]] == [
        [None, "control"],
        [None, "defect"],
    ]
    assert "different base and head conditions (2)" in joined.checks[0].head.evidence
    assert "outside the declared vocabulary (1)" in joined.checks[0].head.evidence


def test_recorded_conditions_do_not_count_incomplete_or_mislabeled_reports():
    from marshal_core.review_check_repeats import RecordedCondition, RecordedConditions

    row = report(check("one", "pass", "fail"))
    metadata = RecordedConditions(
        allowed={"one": ["early"]},
        reports=[{"one": RecordedCondition(base="early", head="early")}, {}],
    )
    result = compare_checks(
        merge_check_repetitions(PATCH, [row, row], recorded_conditions=metadata).checks
    )
    assert len(result["incomparable"]) == 2
    assert not result["regressions"]
    with pytest.raises(ValueError, match="one object per check report"):
        merge_check_repetitions(PATCH, [row, row, row], recorded_conditions=metadata)
    with pytest.raises(ValueError, match="either declared or recorded"):
        merge_check_repetitions(
            PATCH, [row, row], conditions=["early", "early"], recorded_conditions=metadata
        )
    metadata.reports[1]["unknown"] = RecordedCondition(base="early", head="early")
    with pytest.raises(ValueError, match="absent checks"):
        merge_check_repetitions(PATCH, [row, row], recorded_conditions=metadata)
