from hashlib import sha256
import json

import pytest

from marshal_core.cli import main
from marshal_core.review_checks import CheckEvidence, compare_checks
from marshal_core.review_values import (
    EquivalenceCheck,
    EquivalenceRunCheck,
    ObservedValue,
    PathObservations,
    UnavailableValue,
    ValueCheck,
    ValueRun,
    ValueRunCheck,
    merge_value_runs,
    value_check_evidence,
)


def pair(check_id, expected, base, head):
    return ValueCheck(
        id=check_id,
        title=check_id,
        expected=expected,
        base=ObservedValue(value=base),
        head=ObservedValue(value=head),
    )


def evidence(checks, definition="a" * 64):
    return value_check_evidence(
        "patch", checks, base_revision="base", head_revision="head", definition_sha256=definition
    )


def test_exact_values_keep_types_whitespace_and_array_order():
    sample = {"items": [" x ", True, 1], "note": None}
    checks = [
        pair("object-order", sample, sample, {"note": None, "items": [" x ", True, 1]}),
        pair("array-order", sample, sample, {"items": [True, " x ", 1], "note": None}),
        pair("boolean", True, True, 1),
        pair("numeric-form", 1, 1, 1.0),
        pair("string-whitespace", " x ", " x ", "x"),
        pair("nested-whitespace", sample, sample, {"items": ["x", True, 1], "note": None}),
    ]

    result = evidence(checks)
    assert compare_checks(result.checks)["regressions"] == [check.id for check in checks[1:]]
    assert result.patch_sha256 == sha256(b"patch").hexdigest()


def test_observed_null_is_a_value_and_unavailable_states_keep_their_meaning():
    resolved = ObservedValue(value=None)
    newly = ValueCheck(
        id="new",
        title="New capability",
        expected=None,
        base=UnavailableValue(status="not_applicable", evidence="Absent feature"),
        head=ObservedValue(value=False),
    )
    failed_setup = ValueCheck(
        id="error",
        title="Missing harness",
        expected=None,
        base=resolved,
        head=UnavailableValue(status="error", evidence="Setup failed"),
    )

    result = compare_checks(evidence([newly, failed_setup]).checks)
    assert result["newly_applicable_failures"] == ["new"]
    assert result["incomparable"] == ["error"]
    assert result["regressions"] == []


def test_definition_hash_covers_expected_value_and_large_previews_keep_distinct_hashes():
    base, head = "a" * 500 + "b", "a" * 500 + "c"
    first = evidence([pair("long", base, base, head)]).checks[0]
    second = evidence([pair("long", head, base, head)]).checks[0]
    assert first.base.definition_sha256 == first.head.definition_sha256
    assert first.base.definition_sha256 != second.base.definition_sha256
    assert first.head.status == "fail"
    assert len(first.head.evidence) < 600 and first.head.evidence.count("sha256") == 2
    assert first.base.evidence != first.head.evidence


def test_invalid_values_and_duplicate_ids_fail_before_reporting():
    with pytest.raises(ValueError, match="Out of range float"):
        evidence([pair("nan", None, None, float("nan"))])
    with pytest.raises(ValueError, match="IDs must be distinct"):
        evidence([pair("dup", 0, 0, 1), pair(" dup ", 0, 0, 1)])
    with pytest.raises(ValueError, match="64 lowercase hexadecimal digits"):
        evidence([], definition="unknown")


def test_equivalence_compares_within_each_revision():
    def paths(reference, candidate):
        return PathObservations(
            reference=ObservedValue(value=reference), candidate=ObservedValue(value=candidate)
        )

    old = paths([1, 2], [1, 2])
    records = [
        EquivalenceCheck(id="order", title="Output order", base=old, head=paths([1, 2], [2, 1])),
        EquivalenceCheck(id="shared", title="Shared change", base=old, head=paths([3], [3])),
        EquivalenceCheck(id="fixed", title="Repaired ordering", base=paths([1], [2]), head=old),
    ]

    result = compare_checks(evidence(records).checks)
    assert [row["status"] for row in result["comparisons"]] == ["regression", "unchanged", "fixed"]
    assert result["regressions"] == ["order"]
    assert result["comparisons"][0]["head"]["evidence"] == (
        'First difference at "/0". Reference 1. Candidate 2.'
    )


def test_reports_late_difference_using_escaped_path_and_exact_values():
    old = [{"step": n, "state": {"cache/updated~id": True}} for n in range(100)]
    new = list(old)
    new[80] = {"step": 80, "state": {"cache/updated~id": 1}}
    result = evidence([pair("run", old, old, new)]).checks[0]
    assert result.head.evidence == (
        'First difference at "/80/state/cache~1updated~0id". Expected true. Observed 1.'
    )


def test_reports_missing_values_and_root_numeric_change():
    checks = [
        pair("missing-key", {"x": None}, {"x": None}, {}),
        pair("missing-item", [None], [None], []),
        pair("zero", -0.0, -0.0, 0.0),
    ]
    assert [row.head.evidence for row in evidence(checks).checks] == [
        'First difference at "/x". Expected null. Observed <missing>.',
        'First difference at "/0". Expected null. Observed <missing>.',
        'First difference at "". Expected -0.0. Observed 0.0.',
    ]


def test_equivalence_unavailable_paths_preserve_incomparable_outcomes():
    absent = UnavailableValue(status="not_applicable", evidence="Capability absent")
    broken = UnavailableValue(status="error", evidence="Probe setup failed")
    skipped = UnavailableValue(status="skipped", evidence="Probe was skipped")
    observed = ObservedValue(value=None)
    disagrees = PathObservations(reference=observed, candidate=ObservedValue(value=False))
    cases = [
        EquivalenceCheck(
            id="new",
            title="New path",
            head=disagrees,
            base=PathObservations(reference=observed, candidate=absent),
        ),
        EquivalenceCheck(
            id="bad-base",
            title="Failed setup",
            head=disagrees,
            base=PathObservations(reference=broken, candidate=absent),
        ),
        EquivalenceCheck(
            id="skip-base",
            title="Skipped setup",
            head=disagrees,
            base=PathObservations(reference=skipped, candidate=absent),
        ),
    ]
    result = compare_checks(evidence(cases).checks)
    assert result["newly_applicable_failures"] == ["new"]
    assert result["incomparable"] == ["bad-base", "skip-base"]


def test_checks_values_cli_imports_observations_without_model_credentials(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv("MARSHAL_API_KEY", raising=False)
    patch = tmp_path / "change.diff"
    patch.write_text("patch", encoding="utf-8")
    observations = tmp_path / "values.json"
    same = {"status": "observed", "value": 0}
    observations.write_text(
        json.dumps(
            [
                pair("legacy", {"code": "001"}, {"code": "001"}, {"code": 1}).model_dump(),
                {
                    "id": "batch",
                    "title": "Compare paths",
                    "base": {"reference": same, "candidate": same},
                    "head": {
                        "reference": same,
                        "candidate": {"status": "observed", "value": False},
                    },
                },
            ]
        ),
        encoding="utf-8",
    )

    assert (
        main(
            [
                "checks-values",
                str(patch),
                str(observations),
                "--base-revision",
                "base",
                "--head-revision",
                "head",
                "--definition-sha256",
                "a" * 64,
            ]
        )
        == 0
    )
    output = CheckEvidence.model_validate_json(capsys.readouterr().out)
    assert compare_checks(output.checks)["regressions"] == ["legacy", "batch"]


def run_value(identifier, expected, value, definition="a" * 64):
    return ValueRunCheck(
        id=identifier,
        title=identifier,
        expected=expected,
        definition_sha256=definition,
        observation=ObservedValue(value=value),
    )


def test_merge_value_runs_preserves_each_definition_and_handles_mixed_check_types():
    old = ValueRun(
        revision="base",
        checks=[
            run_value("regression", 1, 1),
            run_value("changed-fixture", 1, 1),
            run_value("changed-expectation", 1, 1),
            run_value("changed-kind", None, None),
        ],
    )
    head = ValueRun(
        revision="head",
        checks=[
            run_value("changed-expectation", 2, 1),
            run_value("changed-fixture", 1, 2, definition="b" * 64),
            run_value("regression", 1, 2),
            EquivalenceRunCheck(
                id="changed-kind",
                title="Changed check kind",
                definition_sha256="a" * 64,
                paths=PathObservations(
                    reference=ObservedValue(value=None), candidate=ObservedValue(value=0)
                ),
            ),
        ],
    )
    merged = merge_value_runs("patch", old, head)
    compared = compare_checks(merged.checks)
    assert merged.patch_sha256 == sha256(b"patch").hexdigest()
    assert compared["regressions"] == ["regression"]
    assert compared["incomparable"] == ["changed-expectation", "changed-fixture", "changed-kind"]
    assert merged.checks[-1] == evidence([pair("regression", 1, 1, 2)]).checks[0]


def test_merge_missing_report_entries_remains_incomparable():
    explicit = ValueRunCheck(
        id="introduced",
        title="Feature added",
        definition_sha256="a" * 64,
        expected=True,
        observation=UnavailableValue(status="not_applicable", evidence="Feature absent on base"),
    )
    before = ValueRun(revision="base", checks=[explicit, run_value("base-only", 1, 1)])
    after = ValueRun(
        revision="head",
        checks=[
            run_value("introduced", True, False),
            run_value("head-only", 1, 2),
        ],
    )
    compared = compare_checks(merge_value_runs("patch", before, after).checks)
    assert compared["newly_applicable_failures"] == ["introduced"]
    assert compared["incomparable"] == ["base-only", "head-only"]
    assert compared["regressions"] == []


def test_merge_value_runs_rejects_duplicate_ids_and_keeps_same_revision_incomparable():
    duplicate = ValueRun(
        revision="base",
        checks=[
            run_value("same", 1, 1),
            run_value(" same ", 1, 1),
        ],
    )
    with pytest.raises(ValueError, match="duplicate check ID"):
        merge_value_runs("patch", duplicate, ValueRun(revision="head", checks=[]))
    old = ValueRun(revision="same", checks=[run_value("scope", 1, 1)])
    head = ValueRun(revision="same", checks=[run_value("scope", 1, 2)])
    assert compare_checks(merge_value_runs("patch", old, head).checks)["incomparable"] == ["scope"]


def test_checks_value_runs_cli(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("MARSHAL_API_KEY", raising=False)
    patch, base, head = (tmp_path / name for name in ("change.diff", "base.json", "head.json"))
    patch.write_text("patch", encoding="utf-8")
    old, new = (
        ValueRun(revision=rev, checks=[run_value("test", None, None if rev == "base" else 0)])
        for rev in ("base", "head")
    )
    base.write_text(old.model_dump_json(), encoding="utf-8")
    head.write_text(new.model_dump_json(), encoding="utf-8")
    assert (
        main(
            [
                "checks-value-runs",
                str(patch),
                "--base-report",
                str(base),
                "--head-report",
                str(head),
            ]
        )
        == 0
    )
    assert CheckEvidence.model_validate_json(capsys.readouterr().out) == merge_value_runs(
        "patch", old, new
    )
