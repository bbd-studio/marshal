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
    TimedOutValue,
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


def test_tolerance_is_explicit_and_preserves_types_and_exact_structures():
    def tolerated(identifier, expected, candidate, tolerance):
        return ValueCheck(
            id=identifier,
            title=identifier,
            expected=expected,
            base=ObservedValue(value=expected),
            head=ObservedValue(value=candidate),
            absolute_tolerance=tolerance,
        )

    tests = [
        tolerated("rounding", 0.3, 0.1 + 0.2, 1e-12),
        tolerated("outside", 0.4, 0.5, 1e-12),
        tolerated("numeric-type", 1, 1.0, 1e-12),
        tolerated("boolean", 1, True, 1e-12),
        tolerated("nested-is-exact", [0.3], [0.1 + 0.2], 1e-12),
        tolerated("large-integer", 2**53 + 1, 2**53 + 2, 0.5),
    ]
    result = evidence(tests)
    assert compare_checks(result.checks)["regressions"] == [item.id for item in tests[1:]]
    assert "Absolute tolerance" in result.checks[0].head.evidence
    assert evidence([pair("rounding", 0.3, 0.3, 0.1 + 0.2)]).checks[0].head.status == "fail"
    edge = tolerated("inclusive-bound", 0.2, 0.3, 0.1)
    assert evidence([edge]).checks[0].head.status == "pass"


def test_tolerance_works_with_path_equivalence_and_single_revision_artifacts():
    def paths(value):
        return PathObservations(
            reference=ObservedValue(value=0.3), candidate=ObservedValue(value=value)
        )

    both = EquivalenceCheck(
        id="float", title="Float", absolute_tolerance=1e-12, base=paths(0.3), head=paths(0.1 + 0.2)
    )
    old = EquivalenceRunCheck(
        id="float",
        title="Float",
        absolute_tolerance=1e-12,
        definition_sha256="a" * 64,
        paths=both.base,
    )
    new = EquivalenceRunCheck(
        id="float",
        title="Float",
        absolute_tolerance=1e-12,
        definition_sha256="a" * 64,
        paths=both.head,
    )

    def run(revision, row):
        return ValueRun(revision=revision, checks=[row])

    paired = evidence([both])
    assert paired.checks[0].head.status == "pass"
    assert merge_value_runs("patch", run("base", old), run("head", new)) == paired

    strict = EquivalenceRunCheck(
        id="float", title="Float", definition_sha256="a" * 64, paths=both.head
    )
    joined = merge_value_runs("patch", run("base", old), run("head", strict))
    assert compare_checks(joined.checks)["incomparable"] == ["float"]


@pytest.mark.parametrize("invalid", [0.0, -1.0, float("nan"), float("inf"), True])
def test_tolerance_requires_a_positive_finite_number(invalid):
    with pytest.raises(ValueError):
        ValueCheck(
            id="bad",
            title="Bad tolerance",
            expected=0.0,
            base=ObservedValue(value=0.0),
            head=ObservedValue(value=0.0),
            absolute_tolerance=invalid,
        )


def test_unordered_arrays_keep_duplicates_nested_order_and_types():
    checks = [
        pair("permutation", [2, 1, 1], [2, 1, 1], [1, 2, 1]),
        pair("counts", [2, 1, 1], [2, 1, 1], [1, 2, 2]),
        pair("nested-order", [[1, 2], {"a": 1}], [[1, 2], {"a": 1}], [{"a": 1}, [2, 1]]),
        pair("types", [True, 1], [True, 1], [1.0, 1]),
        pair("different-root", [], [], {"a": 1}),
    ]
    options = {"unordered": True}
    unordered = evidence([check.model_copy(update=options) for check in checks])
    assert compare_checks(unordered.checks)["regressions"] == [check.id for check in checks[1:]]
    assert "matched all 3 array items by count" in unordered.checks[0].head.evidence
    assert "missing items (first value 1, count 1)" in unordered.checks[1].head.evidence
    assert "extra items (first value 2, count 1)" in unordered.checks[1].head.evidence
    assert evidence(checks[:1]).checks[0].head.status == "fail"


def test_unordered_independent_reports_bind_item_counts_and_policy():
    def run(revision, expected, observed, unordered=True):
        return ValueRun(
            revision=revision,
            checks=[
                ValueRunCheck(
                    id="members",
                    title="Members",
                    definition_sha256="a" * 64,
                    unordered=unordered,
                    expected=expected,
                    observation=ObservedValue(value=observed),
                )
            ],
        )

    old = run("base", [2, 1, 1], [1, 2, 1])
    new = run("head", [1, 1, 2], [1, 2])
    match = merge_value_runs("patch", old, new)
    assert (match.checks[0].base.status, match.checks[0].head.status) == ("pass", "fail")
    assert compare_checks(match.checks)["regressions"] == ["members"]

    for changed in (
        run("head", [2, 2, 1], [1, 2, 2]),
        run("head", [2, 1, 1], [2, 1, 1], unordered=False),
    ):
        assert compare_checks(merge_value_runs("patch", old, changed).checks)["incomparable"] == [
            "members"
        ]


def test_unordered_paths_in_paired_and_independent_reports():
    both = EquivalenceCheck(
        id="paths",
        title="Paths",
        unordered=True,
        base=PathObservations(
            reference=ObservedValue(value=["a", "b"]), candidate=ObservedValue(value=["b", "a"])
        ),
        head=PathObservations(
            reference=ObservedValue(value=["a", "b"]), candidate=ObservedValue(value=["a", "a"])
        ),
    )

    def run(revision, paths):
        return ValueRun(
            revision=revision,
            checks=[
                EquivalenceRunCheck(
                    id=both.id,
                    title=both.title,
                    unordered=True,
                    definition_sha256="a" * 64,
                    paths=paths,
                )
            ],
        )

    paired = evidence([both])
    assert merge_value_runs("patch", run("base", both.base), run("head", both.head)) == paired
    assert compare_checks(paired.checks)["regressions"] == ["paths"]
    assert "Candidate array" in paired.checks[0].head.evidence


def test_nested_unordered_preserves_event_order_and_duplicate_counts():
    expected = {"events": [{"type": "start", "a/b~c": [1, True, 1]}, {"type": "done"}]}
    allowed = ["/events/0/a~1b~0c"]
    reordered = {"events": [{"type": "start", "a/b~c": [True, 1, 1]}, {"type": "done"}]}
    missing = {"events": [{"type": "start", "a/b~c": [True, 1]}, {"type": "done"}]}
    changed = {"events": [{"type": "done", "a/b~c": [True, 1, 1]}, {"type": "start"}]}
    controls = [
        pair("same", expected, expected, reordered),
        pair("missing", expected, expected, missing),
        pair("sequence", expected, expected, changed),
    ]
    result = evidence([row.model_copy(update={"unordered_paths": allowed}) for row in controls])
    assert compare_checks(result.checks)["regressions"] == ["missing", "sequence"]
    assert 'First difference at "/events/0/a~1b~0c".' in result.checks[1].head.evidence
    assert "missing items (first value 1, count 1)" in result.checks[1].head.evidence
    assert 'First difference at "/events/0/type".' in result.checks[2].head.evidence


def test_nested_unordered_normalizes_expected_hash_and_preserves_policy():
    def run(revision, data, paths):
        return ValueRun(
            revision=revision,
            checks=[
                ValueRunCheck(
                    id="model",
                    title="model",
                    definition_sha256="a" * 64,
                    unordered_paths=paths,
                    expected=data,
                    observation=ObservedValue(value=data),
                )
            ],
        )

    one = run("base", {"ids": [1, 2], "tags": ["a", "b"]}, ["/tags", "/ids"])
    two = run("head", {"ids": [2, 1], "tags": ["b", "a"]}, ["/ids", "/tags"])
    both = merge_value_runs("patch", one, two)
    assert both.checks[0].base.definition_sha256 == both.checks[0].head.definition_sha256
    different = run("head", {"ids": [2, 1], "tags": ["b", "a"]}, ["/ids"])
    assert compare_checks(merge_value_runs("patch", one, different).checks)["incomparable"] == [
        "model"
    ]


def test_nested_unordered_rejects_invalid_paths_and_checks_equivalence():
    def paths(reference, candidate):
        return PathObservations(
            reference=ObservedValue(value=reference), candidate=ObservedValue(value=candidate)
        )

    good = paths({"items": [[1, 2], [3]]}, {"items": [[3], [1, 2]]})
    bad = paths({"items": [[1, 2], [3]]}, {"items": [[3], [2, 1]]})
    f = EquivalenceCheck(id="paths", title="paths", unordered_paths=["/items"], base=good, head=bad)
    assert compare_checks(evidence([f]).checks)["regressions"] == ["paths"]

    for invalid in ("", "items", "/items/~2bad"):
        with pytest.raises(ValueError, match="non-root JSON pointers"):
            EquivalenceCheck(
                id="paths", title="paths", unordered_paths=[invalid], base=good, head=bad
            )
    with pytest.raises(ValueError, match="cannot contain one another"):
        EquivalenceCheck(
            id="paths", title="paths", unordered_paths=["/items", "/items/0"], base=good, head=bad
        )
    with pytest.raises(ValueError, match="use unordered or unordered_paths"):
        EquivalenceCheck(
            id="paths",
            title="paths",
            unordered=True,
            unordered_paths=["/items"],
            base=good,
            head=bad,
        )
    for nonexistent in ("/typo", "/items/0/0", "/items/03"):
        with pytest.raises(ValueError, match="must identify a reference array"):
            evidence([f.model_copy(update={"unordered_paths": [nonexistent]})])
    different = f.model_copy(update={"head": paths({"items": []}, {"items": None})})
    assert compare_checks(evidence([different]).checks)["regressions"] == ["paths"]


def test_raised_exceptions_distinguish_outcomes_from_harness_errors(tmp_path, capsys):
    patch = tmp_path / "patch.diff"
    patch.write_text("patch")
    path = tmp_path / "checks.json"
    path.write_text(
        json.dumps(
            [
                {
                    "id": "fixed",
                    "title": "Expected validation exception",
                    "expected_exception": {"exception_type": "ValueError"},
                    "base": {"status": "raised", "exception_type": "TypeError"},
                    "head": {
                        "status": "raised",
                        "exception_type": "ValueError",
                        "message": "meaningful",
                    },
                },
                {
                    "id": "wrong-message",
                    "title": "Expected exact message",
                    "expected_exception": {"exception_type": "ValueError", "message": "good"},
                    "base": {"status": "raised", "exception_type": "ValueError", "message": "good"},
                    "head": {
                        "status": "raised",
                        "exception_type": "ValueError",
                        "message": "good ",
                    },
                },
                {
                    "id": "raised",
                    "title": "Return value versus exception",
                    "expected": {"exception_type": "ValueError"},
                    "base": {"status": "observed", "value": {"exception_type": "ValueError"}},
                    "head": {"status": "raised", "exception_type": "ValueError"},
                },
                {
                    "id": "harness",
                    "title": "Stopped before execution",
                    "expected": None,
                    "base": {"status": "observed", "value": None},
                    "head": {"status": "error", "evidence": "Runner failed to start."},
                },
            ]
        )
    )
    assert (
        main(
            [
                "checks-values",
                str(patch),
                str(path),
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
    checked = CheckEvidence.model_validate_json(capsys.readouterr().out)
    result = compare_checks(checked.checks)
    assert [row["status"] for row in result["comparisons"]] == [
        "fixed",
        "regression",
        "regression",
        "incomparable",
    ]
    assert 'raised "ValueError"' in checked.checks[2].head.evidence


def test_raised_message_in_path_equivalence_is_compared_as_recorded():
    from marshal_core.review_values import RaisedValue

    failure = RaisedValue(exception_type="ValueError", message="a")
    base = PathObservations(reference=failure, candidate=failure)
    head = PathObservations(reference=failure, candidate=RaisedValue(exception_type="ValueError"))
    check = EquivalenceCheck(id="path", title="path", base=base, head=head)
    assert compare_checks(evidence([check]).checks)["regressions"] == ["path"]


@pytest.mark.parametrize(
    ("candidate_types", "status"),
    [
        (["TypeError", "KeyError"], "pass"),
        (["KeyError", "TypeError"], "fail"),
        (["TypeError"], "fail"),
        ([], "fail"),
        (None, "error"),
    ],
)
def test_exception_chain_checks_explicit_order_and_missing_observations(candidate_types, status):
    from marshal_core.review_values import ExceptionCheck, ExceptionSpec, RaisedValue

    expected = ExceptionSpec(
        exception_type="ValueError", message="same", cause_types=["TypeError", "KeyError"]
    )
    reference = RaisedValue(**expected.model_dump())
    candidate = RaisedValue(exception_type="ValueError", message="same", cause_types=candidate_types)
    exception = ExceptionCheck(
        id="exception", title="Exception chain", expected_exception=expected,
        base=reference, head=candidate,
    )
    paths = EquivalenceCheck(
        id="paths", title="Path equivalence",
        base=PathObservations(reference=reference, candidate=reference),
        head=PathObservations(reference=reference, candidate=candidate),
    )
    for check in evidence([exception, paths]).checks:
        assert check.head.status == status
        assert 'with explicit cause types ["TypeError","KeyError"]' in check.head.evidence
        if status == "error":
            assert "did not record explicit cause types" in check.head.evidence


def test_exception_chain_distinguishes_an_empty_expectation_in_independent_reports():
    from marshal_core.review_values import ExceptionRunCheck, ExceptionSpec, RaisedValue

    def run(revision, cause_types):
        return ValueRun(revision=revision, checks=[ExceptionRunCheck(
            id="chain", title="An exception without an explicit cause",
            definition_sha256="a" * 64,
            expected_exception=ExceptionSpec(exception_type="ValueError", cause_types=cause_types),
            observation=RaisedValue(exception_type="ValueError", cause_types=[]),
        )])

    base = run("base", [])
    head = ValueRun.model_validate_json(run("head", []).model_dump_json())
    matches = compare_checks(merge_value_runs("patch", base, head).checks)
    assert matches["comparisons"][0]["status"] == "unchanged"
    changed = compare_checks(merge_value_runs("patch", base, run("head", None)).checks)
    assert changed["incomparable"] == ["chain"]


def test_expected_exception_runs_bind_definition_and_round_trip():
    from marshal_core.review_values import ExceptionRunCheck, ExceptionSpec, RaisedValue

    raised = RaisedValue(exception_type="ValueError", message="rule")
    standard = ExceptionSpec(exception_type="ValueError")
    before = ValueRun(
        revision="base",
        checks=[
            ExceptionRunCheck(
                id="r",
                title="r",
                definition_sha256="a" * 64,
                expected_exception=standard,
                observation=raised,
            ),
        ],
    )
    head = ValueRun.model_validate_json(
        before.model_copy(update={"revision": "head"}).model_dump_json()
    )
    assert type(head.checks[0]) is ExceptionRunCheck
    assert not compare_checks(merge_value_runs("patch", before, head).checks)["incomparable"]
    before.checks[0].expected_exception = ExceptionSpec(exception_type="ValueError", message="rule")
    assert compare_checks(merge_value_runs("patch", before, head).checks)["incomparable"] == ["r"]
    normal = ValueRun(
        revision="head",
        checks=[
            ValueRunCheck(
                id="r",
                title="r",
                definition_sha256="a" * 64,
                expected={"exception_type": "ValueError", "message": "rule"},
                observation=ObservedValue(
                    value={"exception_type": "ValueError", "message": "rule"}
                ),
            ),
        ],
    )
    assert compare_checks(merge_value_runs("patch", before, normal).checks)["incomparable"] == ["r"]


def test_extra_fields_are_allowed_only_at_declared_object_paths():
    required = {"response": {"id": "one", "stats": {"count": 7}}}
    benign = {"response": {"id": "one", "stats": {"count": 7}, "latency": 0}, "trace": "new"}
    variations = {
        "compatible": benign,
        "missing": {"response": {"stats": {"count": 7}, "latency": 0}},
        "changed-type": {"response": {"id": "one", "stats": {"count": 7.0}}},
        "changed-value": {"response": {"id": "two", "stats": {"count": 7}}},
        "different-object": {"response": False},
        "strict-child": {"response": {"id": "one", "stats": {"count": 7, "extra": 0}}},
    }
    items = [
        pair(name, required, required, observed).model_copy(
            update={"allow_extra_fields_at": ["", "/response"]}
        )
        for name, observed in variations.items()
    ]
    report = evidence(items)
    assert compare_checks(report.checks)["regressions"] == list(variations)[1:]
    assert "Required fields match" in report.checks[0].head.evidence
    assert 'First difference at "/response/id"' in report.checks[1].head.evidence
    assert "<missing>" in report.checks[1].head.evidence


def test_extra_fields_coexist_with_unordered_child_and_bind_the_policy():
    def run(revision, value, permissions):
        return ValueRun(
            revision=revision,
            checks=[
                ValueRunCheck(
                    id="r",
                    title="r",
                    definition_sha256="a" * 64,
                    expected={"ids": [1, 2]},
                    observation=ObservedValue(value=value),
                    unordered_paths=["/ids"],
                    allow_extra_fields_at=permissions,
                )
            ],
        )

    before = run("base", {"ids": [1, 2]}, [""])
    head = run("head", {"ids": [2, 1], "debug": True}, [""])
    assert merge_value_runs("patch", before, head).checks[0].head.status == "pass"
    stricter = run("head", {"ids": [2, 1], "debug": True}, [])
    assert compare_checks(merge_value_runs("patch", before, stricter).checks)["incomparable"] == [
        "r"
    ]

    raw = before.checks[0].model_dump()
    with pytest.raises(ValueError, match="cannot apply at or below an unordered array"):
        ValueRunCheck.model_validate({**raw, "allow_extra_fields_at": ["/ids/0"]})
    with pytest.raises(ValueError, match="distinct pointers"):
        ValueRunCheck.model_validate({**raw, "allow_extra_fields_at": ["", ""]})
    wrong = run("head", {"ids": [1, 2]}, ["/typo"])
    with pytest.raises(ValueError, match="must identify a reference object"):
        merge_value_runs("patch", before, wrong)


def test_null_equals_missing_is_scoped_to_optional_object_fields():
    old = {"choice": {"finish_reason": None, "logprobs": None}}
    cases = [
        ("benign", {"choice": {"finish_reason": None}}),
        ("required-null", {"choice": {}}),
        ("non-null", {"choice": {"finish_reason": None, "logprobs": False}}),
        ("missing-parent", {}),
    ]
    checks = [
        pair(name, old, old, new).model_copy(
            update={"null_equals_missing_at": ["/choice/logprobs"]}
        )
        for name, new in cases
    ]
    result = evidence(checks)
    assert compare_checks(result.checks)["regressions"] == [
        "required-null",
        "non-null",
        "missing-parent",
    ]
    assert 'First difference at "/choice/finish_reason"' in result.checks[1].head.evidence


def test_null_policy_is_not_bypassed_by_extra_fields():
    expected = {"data": {"id": 12}}
    check = pair("compat", expected, expected, {"data": {"id": 12, "trace": 7}})
    check = check.model_copy(
        update={"null_equals_missing_at": ["/data/trace"], "allow_extra_fields_at": ["/data"]}
    )
    assert compare_checks(evidence([check]).checks)["regressions"] == ["compat"]


def test_independent_null_expectations_bind_the_same_definition():
    def run(revision, expected, observed, pointers):
        return ValueRun(
            revision=revision,
            checks=[
                ValueRunCheck(
                    id="r",
                    title="r",
                    definition_sha256="a" * 64,
                    expected=expected,
                    observation=ObservedValue(value=observed),
                    null_equals_missing_at=pointers,
                )
            ],
        )

    options = ["/output/optional"]
    plain = {"output": {"id": 1}}
    nullable = {"output": {"id": 1, "optional": None}}
    before = run("base", plain, nullable, options)
    after = run("head", nullable, plain, options)
    merged = merge_value_runs("patch", before, after)
    assert merged.checks[0].base.definition_sha256 == merged.checks[0].head.definition_sha256
    assert merged.checks[0].base.status == merged.checks[0].head.status == "pass"
    assert compare_checks(merge_value_runs("patch", before, run("head", plain, plain, [])).checks)[
        "incomparable"
    ] == ["r"]

    invalid = run("head", {"output": [1]}, {"output": [1]}, ["/output/0"])
    with pytest.raises(ValueError, match="must identify a reference object"):
        merge_value_runs("patch", before, invalid)
    record = before.checks[0].model_dump()
    with pytest.raises(ValueError, match="cannot overlap unordered array paths"):
        ValueRunCheck.model_validate(
            {
                **record,
                "null_equals_missing_at": ["/output/2/optional"],
                "unordered_paths": ["/output"],
            }
        )


def test_numeric_relations_verify_fields_in_one_output(tmp_path, capsys):
    patch = tmp_path / "patch.diff"
    patch.write_text("patch")
    path = tmp_path / "checks.json"
    relation = {"left": "/pools/0/free~1slots", "operator": "<=", "right": "/pools/0/capacity"}

    def check(name, candidate):
        return {
            "id": name,
            "title": name,
            "relation": relation,
            "base": {
                "status": "observed",
                "value": {"pools": [{"free/slots": 2, "capacity": 3.0}]},
            },
            "head": candidate,
        }

    rows = [
        check(
            "valid",
            {"status": "observed", "value": {"pools": [{"free/slots": 88, "capacity": 88.0}]}},
        ),
        check(
            "wrong", {"status": "observed", "value": {"pools": [{"free/slots": 5, "capacity": 4}]}}
        ),
        check("missing", {"status": "observed", "value": {"pools": [{"capacity": 5}]}}),
        check(
            "boolean",
            {"status": "observed", "value": {"pools": [{"free/slots": False, "capacity": 4}]}},
        ),
        check("unavailable", {"status": "error", "evidence": "Runner unavailable."}),
        check("raised", {"status": "raised", "exception_type": "RuntimeError"}),
    ]
    path.write_text(json.dumps(rows))
    assert (
        main(
            [
                "checks-values",
                str(patch),
                str(path),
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
    result = CheckEvidence.model_validate_json(capsys.readouterr().out)
    report = compare_checks(result.checks)
    assert report["regressions"] == ["wrong", "missing", "boolean", "raised"]
    assert report["incomparable"] == ["unavailable"]
    assert "Observed left <missing> and right 5." in result.checks[2].head.evidence


def test_numeric_relations_bind_policy_in_independent_reports():
    from marshal_core.review_values import NumericRelation, NumericRelationRunCheck

    def run(revision, op, values):
        return ValueRun(
            revision=revision,
            checks=[
                NumericRelationRunCheck(
                    id="rel",
                    title="rel",
                    definition_sha256="a" * 64,
                    relation=NumericRelation(left="/lowest", operator=op, right="/highest"),
                    observation=ObservedValue(value=values),
                ),
            ],
        )

    base = run("base", "<", {"lowest": 2**53, "highest": 2**53 + 1})
    head = run("head", "<", {"lowest": 2**53, "highest": float(2**53)})
    encoded = ValueRun.model_validate_json(head.model_dump_json())
    merged = merge_value_runs("patch", base, encoded)
    assert compare_checks(merged.checks)["regressions"] == ["rel"]
    drift = run("head", "<=", {"lowest": 1, "highest": 1})
    assert compare_checks(merge_value_runs("patch", base, drift).checks)["incomparable"] == ["rel"]

    nan = run("head", "<", {"lowest": float("nan"), "highest": 1})
    merged_nan = merge_value_runs("patch", base, nan)
    assert "Both operands must resolve to finite numbers" in merged_nan.checks[0].head.evidence
    for bad in ("x", "/x~z"):
        with pytest.raises(ValueError, match="must be JSON pointers"):
            NumericRelation(left=bad, operator="<=", right="/highest")


def test_numeric_relations_sum_fields_and_variable_length_arrays(tmp_path, capsys):
    patch, observations = (tmp_path / name for name in ("change.diff", "values.json"))
    patch.write_text("patch")

    def row(name, operand, old, new):
        return {
            "id": name,
            "title": name,
            "relation": {"left": "/total", "operator": "==", "right": operand},
            "base": {"status": "observed", "value": old},
            "head": {"status": "observed", "value": new},
        }

    rows = [
        row(
            "precise-decimals",
            {"sum": ["/cached", "/new"]},
            {"total": 0.3, "cached": 0.1, "new": 0.2},
            {"total": 0.3, "cached": 0.05, "new": 0.25},
        ),
        row(
            "arrays",
            {"sum_array": "/runs", "item": "/count"},
            {"total": 2, "runs": [{"count": 2}]},
            {"total": 6, "runs": [{"count": 2}, {"count": 4}]},
        ),
        row(
            "empty",
            {"sum_array": "/values"},
            {"total": 0, "values": []},
            {"total": 1, "values": [1]},
        ),
        row(
            "missing-count",
            {"sum_array": "/runs", "item": "/count"},
            {"total": 2, "runs": [{"count": 2}]},
            {"total": 2, "runs": [{}]},
        ),
        row(
            "boolean",
            {"sum": ["/cached", "/new"]},
            {"total": 3, "cached": 1, "new": 2},
            {"total": 3, "cached": True, "new": 2},
        ),
        row(
            "not-array",
            {"sum_array": "/values"},
            {"total": 0, "values": []},
            {"total": 0, "values": None},
        ),
    ]
    observations.write_text(json.dumps(rows))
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
    report = CheckEvidence.model_validate_json(capsys.readouterr().out)
    assert compare_checks(report.checks)["regressions"] == ["missing-count", "boolean", "not-array"]
    assert "item 0 at '/count' (<missing>)" in report.checks[3].head.evidence
    assert "sum 0 from 0 members" in report.checks[2].base.evidence


def test_sum_operand_canonicalizes_term_order_and_keeps_repeated_terms():
    from marshal_core.review_values import NumericRelation, NumericRelationRunCheck, NumericSum

    def run(revision, terms):
        return ValueRun(
            revision=revision,
            checks=[
                NumericRelationRunCheck(
                    id="r",
                    title="r",
                    definition_sha256="a" * 64,
                    relation=NumericRelation(
                        left="/total", operator="==", right=NumericSum(sum=terms)
                    ),
                    observation=ObservedValue(value={"total": 5, "x": 2, "y": 1}),
                )
            ],
        )

    base = run("base", ["/y", "/x", "/x"])
    head = run("head", ["/x", "/y", "/x"])
    result = merge_value_runs("patch", base, head)
    assert result.checks[0].base.status == result.checks[0].head.status == "pass"
    assert result.checks[0].base.definition_sha256 == result.checks[0].head.definition_sha256
    changed = run("head", ["/x", "/y"])
    assert compare_checks(merge_value_runs("patch", base, changed).checks)["incomparable"] == ["r"]
    with pytest.raises(ValueError, match="must be JSON pointers"):
        NumericSum(sum=["invalid"])


def test_collection_relations_report_the_first_failing_item_and_keep_empty_arrays_valid():
    from marshal_core.review_values import NumericRelation, NumericRelationCheck

    rule = NumericRelation(
        for_each="/pools~1active",
        left="/free",
        operator="<=",
        right={"sum": ["/used", "/free_capacity"]},
    )
    normal = {"pools/active": [{"free": 3, "used": 1, "free_capacity": 2}]}
    wrong = {
        "pools/active": [
            {"free": 1, "used": 2, "free_capacity": 7},
            {"free": 8, "used": 2, "free_capacity": 1},
            {"free": 9, "used": 1, "free_capacity": 2},
        ]
    }

    def check(name, head):
        return NumericRelationCheck(
            id=name,
            title=name,
            relation=rule,
            base=ObservedValue(value=normal),
            head=ObservedValue(value=head),
        )

    result = evidence(
        [check("wrong", wrong), check("empty", {"pools/active": []}), check("missing", {})]
    )
    assert compare_checks(result.checks)["regressions"] == ["wrong", "missing"]
    assert 'Relation failed at "/pools~1active/1".' in result.checks[0].head.evidence
    assert "Relation held for 0 array elements" in result.checks[1].head.evidence
    assert "<missing>" in result.checks[2].head.evidence


def test_collection_relation_binds_scoping_without_changing_legacy_definitions():
    from marshal_core.review_values import NumericRelation, NumericRelationRunCheck

    def run(revision, pointer, data):
        return ValueRun(
            revision=revision,
            checks=[
                NumericRelationRunCheck(
                    id="r",
                    title="r",
                    definition_sha256="a" * 64,
                    relation=NumericRelation(
                        for_each=pointer, left="/actual", operator="==", right="/expected"
                    ),
                    observation=ObservedValue(value=data),
                )
            ],
        )

    one = {"actual": 7, "expected": 7}
    a = run("base", "", [one])
    b = run("head", "", [one, {"actual": 8, "expected": 9}])
    assert compare_checks(merge_value_runs("patch", a, b).checks)["regressions"] == ["r"]
    assert compare_checks(merge_value_runs("patch", a, run("head", None, one)).checks)[
        "incomparable"
    ] == ["r"]


def test_array_counts_check_projected_uniqueness_and_report_duplicate_paths():
    from marshal_core.review_values import NumericRelation, NumericRelationCheck

    relation = NumericRelation(
        left={"count_array": "/pool~1items"},
        operator="==",
        right={"count_array": "/pool~1items", "item": "/key~0", "distinct": True},
    )

    def check(name, items):
        return NumericRelationCheck(
            id=name,
            title=name,
            relation=relation,
            base=ObservedValue(value={"pool/items": [{"key~": True}, {"key~": 1}]}),
            head=ObservedValue(value={"pool/items": items}),
        )

    result = evidence(
        [
            check("duplicate", [{"key~": {"b": 2, "a": 1}}, {"key~": {"a": 1, "b": 2}}]),
            check("missing", [{"key~": None}, {}]),
            check("empty", []),
            check("wrong_shape", {}),
        ]
    )
    assert compare_checks(result.checks)["regressions"] == ["duplicate", "missing", "wrong_shape"]
    assert 'first repeated value at "/pool~1items/0/key~0" and "/pool~1items/1/key~0"' in (
        result.checks[0].head.evidence
    )
    assert 'missing member at "/pool~1items/1/key~0"' in result.checks[1].head.evidence
    assert "distinct count 0" in result.checks[2].head.evidence


def test_array_count_definitions_distinguish_length_from_distinct_count():
    from marshal_core.review_values import NumericRelation, NumericRelationRunCheck

    def run(revision, distinct):
        return ValueRun(
            revision=revision,
            checks=[
                NumericRelationRunCheck(
                    id="count",
                    title="count",
                    definition_sha256="b" * 64,
                    relation=NumericRelation(
                        for_each="",
                        left={"count_array": "/items", "distinct": distinct},
                        operator="==",
                        right="/expected",
                    ),
                    observation=ObservedValue(value=[{"items": [2, 2], "expected": 2}]),
                )
            ],
        )

    base = run("base", False)
    head = run("head", True)
    result = merge_value_runs("patch", base, head)
    assert compare_checks(result.checks)["incomparable"] == ["count"]
    assert result.checks[0].base.status == "pass"
    assert result.checks[0].head.status == "fail"
    assert 'Relation failed at "/0"' in result.checks[0].head.evidence


def test_item_fields_compare_records_by_selected_paths_and_preserve_pairings():
    reference = [
        {"id": "a", "stats/v": {"name~": "first"}, "metadata": "expected"},
        {"id": "b", "stats/v": {"name~": "second"}},
    ]
    actual = [
        {"id": "a", "stats/v": {"name~": "first"}},
        {"id": "b", "stats/v": {"name~": "second"}, "metadata": "actual"},
    ]

    def check(name, items, *, unordered=False):
        return ValueCheck(
            id=name,
            title=name,
            item_fields=["/id", "/stats~1v/name~0"],
            unordered=unordered,
            expected=reference,
            base=ObservedValue(value=actual),
            head=ObservedValue(value=items),
        )

    result = evidence(
        [
            check("ordered", actual[::-1]),
            check("unordered", actual[::-1], unordered=True),
            check(
                "crossed",
                [
                    {"id": "a", "stats/v": actual[1]["stats/v"]},
                    {"id": "b", "stats/v": actual[0]["stats/v"]},
                ],
                unordered=True,
            ),
            check("missing", [actual[0], {"id": "b", "stats/v": {}}]),
            check("duplicate", [actual[0], actual[0]], unordered=True),
        ]
    )
    assert set(compare_checks(result.checks)["regressions"]) == {
        "crossed",
        "duplicate",
        "missing",
        "ordered",
    }
    assert 'First difference at "/0/id"' in result.checks[0].head.evidence
    assert 'missing selected field at "/1/stats~1v/name~0"' in result.checks[3].head.evidence

    observed = ObservedValue(value=actual)
    raised = {"status": "raised", "exception_type": "ValueError"}
    both_raise = EquivalenceCheck.model_validate(
        {
            "id": "paths",
            "title": "paths",
            "item_fields": ["/id"],
            "base": PathObservations(reference=observed, candidate=observed),
            "head": {"reference": raised, "candidate": raised},
        }
    )
    assert compare_checks(evidence([both_raise]).checks)["regressions"] == ["paths"]


def test_item_field_fingerprint_ignores_unselected_data_only():
    def run(revision, fields, note):
        sample = [{"id": "a", "note": note, "other": "constant"}]
        return ValueRun(
            revision=revision,
            checks=[
                ValueRunCheck(
                    id="fields",
                    title="fields",
                    definition_sha256="a" * 64,
                    item_fields=fields,
                    expected=sample,
                    observation=ObservedValue(value=sample),
                )
            ],
        )

    before = run("base", ["/id", "/other"], "base")
    after = run("head", ["/other", "/id"], "head")
    assert compare_checks(merge_value_runs("patch", before, after).checks)["incomparable"] == []
    changed = run("head", ["/id", "/note"], "head")
    assert compare_checks(merge_value_runs("patch", before, changed).checks)["incomparable"] == [
        "fields"
    ]


def test_selected_array_items_preserve_order_counts_and_original_locations():
    first = {"kind": "transfer", "result/id": 1}
    second = {"kind": "transfer", "result/id": 2}
    log = {"kind": "diagnostic"}
    contract = [first, second]

    def check(name, rows):
        return ValueCheck(
            id=name, title=name, expected=contract,
            select_items={"path": "/kind", "equals": "transfer"},
            item_fields=["/result~1id"],
            base=ObservedValue(value=[log, first, log, second]),
            head=ObservedValue(value=rows),
        )

    result = evidence([
        check("different-logs", [first, second, log]),
        check("reordered", [log, log, second, first]),
        check("duplicate", [first, log, second, log, second]),
        check("lost", [first, log]),
        check("unclassified", [first, {"result/id": 2}]),
        check("missing-field", [first, log, {"kind": "transfer"}]),
    ])
    assert compare_checks(result.checks)["regressions"] == [
        "reordered", "duplicate", "lost", "unclassified", "missing-field",
    ]
    assert 'Observed original path "/2/result~1id"' in result.checks[1].head.evidence
    assert 'Observed original path "/4"' in result.checks[2].head.evidence
    assert "Observed has no item at the selected position" in result.checks[3].head.evidence
    assert 'Missing selector field at "/1/kind"' in result.checks[4].head.evidence
    assert 'missing selected field at "/2/result~1id"' in result.checks[5].head.evidence


def test_selected_array_items_work_without_projection_and_bind_selector_in_reports():
    selected = {"kind": None, "body": {"left": [1]}}
    unrelated = {"kind": False}
    ignore = {"path": "/kind", "equals": None}

    def run(revision, selector, expected):
        return ValueRun(revision=revision, checks=[
            ValueRunCheck(
                id="stream", title="stream", definition_sha256="b" * 64,
                expected=expected, select_items=selector,
                observation=ObservedValue(value=[unrelated, selected]),
            ),
        ])

    base = run("base", ignore, [selected])
    head = run("head", ignore, [unrelated, selected])
    stable = merge_value_runs("patch", base, head)
    assert compare_checks(stable.checks)["incomparable"] == []
    assert stable.checks[0].head.status == "pass"
    changed = run("head", {**ignore, "equals": False}, [unrelated, selected])
    assert compare_checks(merge_value_runs("patch", base, changed).checks)["incomparable"] == ["stream"]

    reference = ObservedValue(value=[selected, unrelated])
    same = PathObservations(reference=reference, candidate=reference)
    mismatch = PathObservations(reference=reference, candidate=ObservedValue(value=[
        unrelated, {"kind": None, "body": {"left": [2]}},
    ]))
    pair = EquivalenceCheck(
        id="paths", title="paths", base=same, head=mismatch, select_items=ignore,
    )
    report = evidence([pair])
    assert compare_checks(report.checks)["regressions"] == ["paths"]
    assert 'Candidate original path "/1/body/left/0"' in report.checks[0].head.evidence


def test_nested_selections_preserve_envelope_and_original_locations():
    rule = {"/response/events~1trace": {"path": "/kind", "equals": "result"}}
    first = {"kind": "result", "value": 1}
    second = {"kind": "result", "value": 2}
    log = {"kind": "diagnostic"}

    def payload(items, schema=1):
        return {"response": {"events/trace": items}, "schema": schema}

    expected = payload([first, second])

    def check(name, actual):
        return ValueCheck(
            id=name, title=name, expected=expected, select_items_at=rule,
            base=ObservedValue(value=payload([log, first, second])),
            head=ObservedValue(value=actual),
        )

    result = evidence([
        check("logs", payload([first, log, second, log])),
        check("envelope", payload([first, log, second], schema=2)),
        check("order", payload([log, log, second, first])),
        check("unclassified", payload([first, {}])),
        check("missing-array", {"response": {}, "schema": 1}),
        check("wrong-type", payload(None)),
    ])
    assert compare_checks(result.checks)["regressions"] == [
        "envelope", "order", "unclassified", "missing-array", "wrong-type",
    ]
    assert 'First difference at "/schema"' in result.checks[1].head.evidence
    assert 'Observed original path "/response/events~1trace/2/value"' in result.checks[2].head.evidence
    assert 'Missing selector field at "/response/events~1trace/1/kind"' in result.checks[3].head.evidence
    assert 'missing selected array at "/response/events~1trace"' in result.checks[4].head.evidence
    assert 'must contain an array at "/response/events~1trace"' in result.checks[5].head.evidence


def test_nested_selections_compose_with_disjoint_policies_and_bind_definitions():
    selector = {"path": "/kind", "equals": None}
    kept = {"kind": None, "event": "done"}
    noise = {"kind": "log", "message": "trace"}
    observations = {
        "rows": [noise, kept], "units": ["b", "a"], "metrics": {"latency": 2.01},
        "checks": [{"events": [noise]}],
    }
    exact = {
        "rows": [kept], "units": ["a", "b"], "metrics": {"latency": 2.0},
        "checks": [{"events": []}],
    }
    rule = {"/rows": selector, "/checks/0/events": selector}

    def run(revision, expected, selection=rule):
        return ValueRun(revision=revision, checks=[ValueRunCheck(
            id="structured", title="structured", definition_sha256="c" * 64, expected=expected,
            observation=ObservedValue(value=observations), select_items_at=selection,
            absolute_tolerances_at={"/metrics/latency": 0.02}, unordered_paths=["/units"],
        )])

    before = run("base", exact)
    normalized = run("head", {**exact, "rows": [noise, kept]})
    merged = merge_value_runs("patch", before, normalized)
    assert merged.checks[0].head.status == "pass"
    assert not compare_checks(merged.checks)["incomparable"]
    changed = run("head", exact, {**rule, "/rows": {"path": "/kind", "equals": False}})
    assert compare_checks(merge_value_runs("patch", before, changed).checks)["incomparable"] == [
        "structured",
    ]
    paths = PathObservations(
        reference=ObservedValue(value=exact), candidate=ObservedValue(value=observations),
    )
    equality = EquivalenceCheck(
        id="nested-paths", title="nested paths", base=paths, head=paths, select_items_at=rule,
        absolute_tolerances_at={"/metrics/latency": 0.02}, unordered_paths=["/units"],
    )
    assert evidence([equality]).checks[0].head.status == "pass"
    with pytest.raises(ValueError, match="cannot contain one another"):
        run("head", exact, {**rule, "/checks": selector})
    with pytest.raises(ValueError, match="cannot overlap selected arrays"):
        EquivalenceCheck(
            id="overlap", title="overlap", base=paths, head=paths,
            select_items_at=rule, unordered_paths=["/checks"],
        )


def test_candidate_subset_accepts_partial_batches_but_requires_membership_and_multiplicity():
    allowed = [{"id": 1}, {"id": 1}, {"id": 2}]

    def check(name, items):
        return ValueCheck(
            id=name,
            title=name,
            candidate_subset=True,
            item_fields=["/id"],
            expected=allowed,
            base=ObservedValue(value=[{"id": 2}, {"id": 1, "debug": "different"}]),
            head=ObservedValue(value=items),
        )

    result = evidence(
        [
            check("absent", []),
            check("duplicate-allowed", [{"id": 1}, {"id": 1}]),
            check("unknown", [{"id": 1}, {"id": 3}]),
            check("duplicate-excess", [{"id": 2}, {"id": 2}]),
            check("wrong-shape", {"id": 1}),
        ]
    )
    assert compare_checks(result.checks)["regressions"] == [
        "unknown",
        "duplicate-excess",
        "wrong-shape",
    ]
    assert 'item at "/1" exceeds the count allowed' in result.checks[2].head.evidence
    assert 'Item {"/id":3}' in result.checks[2].head.evidence


def test_candidate_subset_normalizes_reference_order_but_hashes_policy_and_counts():
    def run(revision, inventory, subset=True):
        return ValueRun(
            revision=revision,
            checks=[
                ValueRunCheck(
                    id="partial",
                    title="partial",
                    definition_sha256="d" * 64,
                    candidate_subset=subset,
                    expected=inventory,
                    observation=ObservedValue(value=[True]),
                )
            ],
        )

    base = run("base", [True, 1])
    same = merge_value_runs("patch", base, run("head", [1, True]))
    assert same.checks[0].base.status == same.checks[0].head.status == "pass"
    for changed in (run("head", [True, 1, 1]), run("head", [True, 1], subset=False)):
        assert compare_checks(merge_value_runs("patch", base, changed).checks)["incomparable"] == [
            "partial"
        ]
    type_mismatch = ValueCheck(
        id="strict",
        title="strict",
        candidate_subset=True,
        expected=[True],
        base=ObservedValue(value=[True]),
        head=ObservedValue(value=[1]),
    )
    assert compare_checks(evidence([type_mismatch]).checks)["regressions"] == ["strict"]


def test_application_outcome_changes_keep_status_and_ignore_exception_messages():
    from marshal_core.review_values import ExceptionCheck, ExceptionSpec, RaisedValue

    def check(label, before, after):
        return ExceptionCheck(
            id=label,
            title=label,
            expected_exception=ExceptionSpec(exception_type="ValueError", message="expected"),
            base=before,
            head=after,
        )

    err = RaisedValue(exception_type="ValueError", message="expected")
    wrong = RaisedValue(exception_type="TypeError", message="unexpected")
    rows = [
        check("wrong-value", ObservedValue(value={}), wrong),
        check("changed-type", wrong, err),
        check(
            "changed-message", wrong, RaisedValue(exception_type="TypeError", message="different")
        ),
        check("setup-error", wrong, UnavailableValue(status="error", evidence="Setup failed.")),
    ]
    report = compare_checks(evidence(rows).checks)
    assert report["outcome_changes"] == ["wrong-value", "changed-type"]
    assert report["persistent_failures"] == ["wrong-value", "changed-message"]
    assert "outcome" not in report["comparisons"][3]["head"]
    assert report["comparisons"][0]["base"]["outcome"] == {"kind": "returned"}
    assert report["comparisons"][1]["head"]["outcome"] == {
        "kind": "raised",
        "exception_type": "ValueError",
    }


def test_pending_application_at_deadline_is_a_failure_and_not_a_measurement_error():
    timeout = TimedOutValue(deadline_ms=700, progress={"completed": 0})
    initial = pair("pending", 0, 0, 0).model_copy(update={"head": timeout})
    harness_error = initial.model_copy(update={
        "id": "harness",
        "head": UnavailableValue(status="error", evidence="Verifier failed during setup."),
    })
    changed_deadline = initial.model_copy(update={
        "id": "different-deadlines",
        "base": timeout,
        "head": TimedOutValue(deadline_ms=300),
    })
    report = compare_checks(evidence([initial, harness_error, changed_deadline]).checks)
    assert report["regressions"] == ["pending"]
    assert report["incomparable"] == ["harness", "different-deadlines"]
    assert report["outcome_changes"] == ["pending"]
    head = report["comparisons"][0]["head"]
    assert head["outcome"] == {"kind": "timed_out", "deadline_ms": 700}
    assert "did not complete within 700 ms" in head["evidence"]


def test_pending_application_is_distinct_from_a_timeout_exception():
    from marshal_core.review_values import ExceptionCheck, ExceptionSpec, RaisedValue

    check = ExceptionCheck(
        id="raised-timeout", title="Operation raises TimeoutError",
        expected_exception=ExceptionSpec(exception_type="TimeoutError"),
        base=RaisedValue(exception_type="TimeoutError"),
        head=TimedOutValue(deadline_ms=700),
    )
    report = compare_checks(evidence([check]).checks)
    assert report["regressions"] == ["raised-timeout"]
    assert report["outcome_changes"] == ["raised-timeout"]


def test_candidate_timeout_fails_equivalence_and_reference_timeout_is_indeterminate():
    complete = ObservedValue(value=2)
    timed_out = TimedOutValue(deadline_ms=700)
    valid = PathObservations(reference=complete, candidate=complete)
    absent = EquivalenceCheck(
        id="candidate-pending", title="Candidate completes", base=valid,
        head=PathObservations(reference=complete, candidate=timed_out),
    )
    bad_oracle = EquivalenceCheck(
        id="reference-pending", title="Reference completes", base=valid,
        head=PathObservations(reference=timed_out, candidate=complete),
    )
    report = compare_checks(evidence([absent, bad_oracle]).checks)
    assert report["regressions"] == ["candidate-pending"]
    assert report["incomparable"] == ["reference-pending"]


def test_scoped_tolerance_matches_only_configured_numeric_fields():
    expected = {"bounds": [{"elapsed/s": 0.3, "exact": 0.3}], "count": 2}

    def check(label, amount, exact=0.3, count=2):
        return ValueCheck(
            id=label,
            title=label,
            expected=expected,
            absolute_tolerances_at={"/bounds/0/elapsed~1s": 1e-6},
            base=ObservedValue(value=expected),
            head=ObservedValue(
                value={"bounds": [{"elapsed/s": amount, "exact": exact}], "count": count}
            ),
        )

    rows = [
        check("rounding", 0.30000000001),
        check("strict-sibling", 0.30000000001, exact=0.30000000001),
        check("wrong-count", 0.30000000001, count=3),
        check("large-error", 0.31),
        check("wrong-type", True),
    ]
    result = compare_checks(evidence(rows).checks)
    assert result["regressions"] == ["strict-sibling", "wrong-count", "large-error", "wrong-type"]
    assert "field tolerances satisfied" in result["comparisons"][0]["head"]["evidence"]
    assert 'First difference at "/bounds/0/exact"' in result["comparisons"][1]["head"]["evidence"]
    assert (
        'First difference at "/bounds/0/elapsed~1s"' in result["comparisons"][3]["head"]["evidence"]
    )


def test_independent_scoped_tolerance_runs_bind_policy_and_require_reference_numbers():
    def run(revision, thresholds):
        return ValueRun(
            revision=revision,
            checks=[
                ValueRunCheck(
                    id="value",
                    title="value",
                    definition_sha256="d" * 64,
                    expected={"value": 0.3},
                    observation=ObservedValue(value={"value": 0.30000001}),
                    absolute_tolerances_at=thresholds,
                )
            ],
        )

    base = run("base", {"/value": 1e-6})
    assert compare_checks(merge_value_runs("patch", base, run("head", {"/value": 1e-7})).checks)[
        "incomparable"
    ] == ["value"]
    with pytest.raises(ValueError, match="finite reference number"):
        merge_value_runs("patch", base, run("head", {"/missing": 1e-6}))
    with pytest.raises(ValueError, match="non-root JSON pointers"):
        run("head", {"": 1e-6})


def test_relative_tolerance_uses_reference_magnitude_with_an_absolute_floor():
    target = {"large": -100.0, "small": 1e-6, "zero": 0.0, "count": 2}

    def check(name, **updates):
        return ValueCheck(
            id=name,
            title=name,
            expected=target,
            absolute_tolerances_at={"/zero": 1e-9},
            relative_tolerances_at={"/large": 0.1, "/small": 0.1, "/zero": 0.1},
            base=ObservedValue(value=target),
            head=ObservedValue(value={**target, **updates}),
        )

    report = compare_checks(
        evidence(
            [
                check("inside", large=-110.0, small=1.05e-6, zero=1e-9),
                check("reference-bound", large=-110.5),
                check("tiny-scale", small=1.2e-6),
                check("floor", zero=1.2e-9),
                check("strict", count=3),
            ]
        ).checks
    )
    assert report["regressions"] == ["reference-bound", "tiny-scale", "floor", "strict"]
    assert "Relative tolerance 0.1" in report["comparisons"][1]["head"]["evidence"]
    assert "Declared field tolerances satisfied" in report["comparisons"][0]["head"]["evidence"]


def test_relative_tolerance_zero_reference_and_policy_drift_in_independent_runs():
    def run(rev, threshold, candidate):
        return ValueRun(
            revision=rev,
            checks=[
                ValueRunCheck(
                    id="r",
                    title="r",
                    definition_sha256="b" * 64,
                    expected={"metric": 0.0},
                    observation=ObservedValue(value={"metric": candidate}),
                    relative_tolerances_at={"/metric": threshold},
                )
            ],
        )

    base = run("base", 1e-6, 0.0)
    assert compare_checks(merge_value_runs("patch", base, run("head", 1e-6, 1e-20)).checks)[
        "regressions"
    ] == ["r"]
    assert compare_checks(merge_value_runs("patch", base, run("head", 1e-4, 0.0)).checks)[
        "incomparable"
    ] == ["r"]


def test_numeric_array_extremes_check_exact_limits_and_locate_the_first_extreme():
    from marshal_core.review_values import NumericRelationCheck

    large = 2**70
    base = {"samples/list": [{"bytes": large - 1}, {"bytes": large}], "budget": large}

    def check(name, rows, extreme="max", operator="<="):
        return NumericRelationCheck.model_validate(
            {
                "id": name,
                "title": name,
                "relation": {
                    "left": {"extreme": extreme, "array": "/samples~1list", "item": "/bytes"},
                    "operator": operator,
                    "right": "/budget",
                },
                "base": {"status": "observed", "value": base},
                "head": {"status": "observed", "value": {"samples/list": rows, "budget": large}},
            }
        )

    result = compare_checks(
        evidence(
            [
                check("peak", [{"bytes": large}, {"bytes": large + 1}, {"bytes": large + 1}]),
                check("empty", []),
                check("missing", [{"bytes": large}, {}]),
                check("boolean", [{"bytes": True}]),
                check("minimum", [{"bytes": large + 2}, {"bytes": large - 3}], "min"),
            ]
        ).checks
    )
    assert result["regressions"] == ["peak", "empty", "missing", "boolean"]
    assert (
        f'max {large + 1} at "/samples~1list/1/bytes"'
        in result["comparisons"][0]["head"]["evidence"]
    )
    assert "nonempty array" in result["comparisons"][1]["head"]["evidence"]
    assert (
        'non-numeric member at "/samples~1list/1/bytes"'
        in result["comparisons"][2]["head"]["evidence"]
    )
    assert (
        f'min {large - 3} at "/samples~1list/1/bytes"'
        in result["comparisons"][4]["head"]["evidence"]
    )


def test_array_extremes_preserve_definition_identity_and_compose_with_local_rules():
    from marshal_core.review_values import NumericRelation, NumericRelationRunCheck

    def run(revision, mode, values):
        return ValueRun(
            revision=revision,
            checks=[
                NumericRelationRunCheck(
                    id="range",
                    title="range",
                    definition_sha256="c" * 64,
                    relation=NumericRelation(
                        left={"extreme": mode, "array": "/values"},
                        operator=">=",
                        right="/limit",
                        for_each="/samples",
                    ),
                    observation=ObservedValue(value={"samples": [{"values": values, "limit": 0}]}),
                )
            ],
        )

    base = run("base", "min", [0, 1])
    regression = merge_value_runs("patch", base, run("head", "min", [1, -1]))
    assert compare_checks(regression.checks)["regressions"] == ["range"]
    assert '"/samples/0"' in regression.checks[0].head.evidence
    assert 'min -1 at "/values/1"' in regression.checks[0].head.evidence
    drift = merge_value_runs("patch", base, run("head", "max", [1, -1]))
    assert compare_checks(drift.checks)["incomparable"] == ["range"]


def test_filtered_numeric_relations_skip_other_records_and_fail_missing_selected_fields():
    from marshal_core.review_values import NumericRelation, NumericRelationCheck

    relation = NumericRelation(
        for_each="/events",
        where={"path": "/meta/kind", "equals": "usage"},
        left="/cached",
        operator="<=",
        right="/total",
    )
    mixed = [
        {"meta": {"kind": "text"}},
        {"meta": {"kind": "usage"}, "cached": 2, "total": 2},
    ]

    def check(id_, rows):
        return NumericRelationCheck(
            id=id_,
            title=id_,
            relation=relation,
            base=ObservedValue(value={"events": mixed}),
            head=ObservedValue(value={"events": rows}),
        )

    result = compare_checks(
        evidence(
            [
                check("sparse", mixed[:1]),
                check("bad-usage", [mixed[0], {**mixed[1], "cached": 3}]),
                check("missing-operand", [mixed[0], {"meta": {"kind": "usage"}, "total": 2}]),
                check("missing-classification", [mixed[0], {"meta": {}}]),
            ]
        ).checks
    )
    assert result["regressions"] == ["bad-usage", "missing-operand", "missing-classification"]
    assert "0 matching array elements of 1" in result["comparisons"][0]["head"]["evidence"]
    assert 'Relation failed at "/events/1"' in result["comparisons"][2]["head"]["evidence"]
    assert (
        'Missing selector field at "/events/1/meta/kind"'
        in result["comparisons"][3]["head"]["evidence"]
    )
    with pytest.raises(ValueError, match="requires for_each"):
        NumericRelation(
            left="", operator="==", right="", where={"path": "/kind", "equals": "usage"}
        )


def test_filtered_numeric_relations_match_scalar_types_and_bind_null_selectors():
    from marshal_core.review_values import NumericRelation, NumericRelationRunCheck

    def run(revision, selector):
        return ValueRun(
            revision=revision,
            checks=[
                NumericRelationRunCheck(
                    id="selected",
                    title="selected",
                    definition_sha256="e" * 64,
                    relation=NumericRelation(
                        for_each="",
                        where={"path": "/kind", "equals": selector},
                        left="/a",
                        operator="==",
                        right="/b",
                    ),
                    observation=ObservedValue(
                        value=[
                            {"kind": 1, "a": 2, "b": 3},
                            {"kind": True, "a": 4, "b": 4},
                            {"kind": None, "a": 5, "b": 5},
                        ]
                    ),
                )
            ],
        )

    at_null = run("base", None)
    result = merge_value_runs("patch", at_null, run("head", None))
    assert result.checks[0].head.status == "pass"
    for selector in (True, 1):
        changed = merge_value_runs("patch", at_null, run("head", selector))
        assert compare_checks(changed.checks)["incomparable"] == ["selected"]
        assert changed.checks[0].head.status == ("pass" if selector is True else "fail")


def test_filtered_counts_detect_missing_duplicate_and_unclassified_records():
    from marshal_core.review_values import NumericRelationCheck

    usage = {"kind": "usage", "id": 3}
    body = {"kind": "text"}

    def check(label, rows, *, distinct=False):
        options = {"distinct": True, "item": "/id"} if distinct else {}
        return NumericRelationCheck.model_validate(
            {
                "id": label,
                "title": label,
                "relation": {
                    "left": {
                        "count_array": "/events",
                        "where": {"path": "/kind", "equals": "usage"},
                        **options,
                    },
                    "operator": "==",
                    "right": "/expected",
                },
                "base": {"status": "observed", "value": {"events": [body, usage], "expected": 1}},
                "head": {"status": "observed", "value": {"events": rows, "expected": 1}},
            }
        )

    result = compare_checks(
        evidence(
            [
                check("missing", [body, body]),
                check("duplicate", [usage, usage]),
                check("unclassified", [{}, usage]),
                check("distinct", [body, usage, usage], distinct=True),
                check("missing-id", [body, {"kind": "usage"}], distinct=True),
            ]
        ).checks
    )
    assert result["regressions"] == ["missing", "duplicate", "unclassified", "missing-id"]
    assert "count 0 matching members of 2" in result["comparisons"][0]["head"]["evidence"]
    assert (
        'Missing selector field at "/events/0/kind"' in result["comparisons"][2]["head"]["evidence"]
    )
    assert (
        "distinct count 1 from 2 matching members" in result["comparisons"][3]["head"]["evidence"]
    )


def test_filtered_count_selector_changes_definition_in_independent_reports():
    from marshal_core.review_values import NumericRelation, NumericRelationRunCheck

    def run(rev, selected):
        return ValueRun(
            revision=rev,
            checks=[
                NumericRelationRunCheck(
                    id="count",
                    title="count",
                    definition_sha256="d" * 64,
                    relation=NumericRelation(
                        left={
                            "count_array": "/events",
                            "where": {"path": "/kind", "equals": selected},
                        },
                        operator="==",
                        right="/expected",
                    ),
                    observation=ObservedValue(value={"events": [{"kind": None}], "expected": 1}),
                )
            ],
        )

    base = run("base", None)
    assert merge_value_runs("patch", base, run("head", None)).checks[0].head.status == "pass"
    result = merge_value_runs("patch", base, run("head", False))
    assert compare_checks(result.checks)["incomparable"] == ["count"]
    assert result.checks[0].head.status == "fail"


def test_filtered_array_sums_include_only_matching_numeric_members():
    from marshal_core.review_values import NumericRelation, NumericRelationCheck

    relation = NumericRelation(
        left="/total",
        operator="==",
        right={
            "sum_array": "/events~1out",
            "item": "/amount",
            "where": {"path": "/kind", "equals": None},
        },
    )
    included = [{"kind": None, "amount": 0.1}, {"kind": None, "amount": 0.2}]
    ignored = [{"kind": False, "amount": 200}, {"kind": "diagnostic"}]

    def observation(rows, total):
        return ObservedValue(value={"events/out": rows, "total": total})

    base = observation(included + ignored, 0.3)
    heads = {
        "same": base,
        "no-matches": observation(ignored, 0),
        "wrong-total": observation(included + ignored, 0.2),
        "missing-kind": observation([ignored[0], {}], 0),
        "missing-amount": observation([ignored[0], {"kind": None}], 0),
    }
    reports = evidence([
        NumericRelationCheck(id=key, title=key, relation=relation, base=base, head=head)
        for key, head in heads.items()
    ]).checks
    assert compare_checks(reports)["regressions"] == ["wrong-total", "missing-kind", "missing-amount"]
    assert "sum 3/10 from 2 matching members of 4" in reports[0].head.evidence
    assert "sum 0 from 0 matching members of 2" in reports[1].head.evidence
    assert '"/events~1out/1/kind"' in reports[3].head.evidence
    assert '"/events~1out/1/amount" (<missing>)' in reports[4].head.evidence


def test_filtered_sum_selector_is_bound_in_independent_reports():
    from marshal_core.review_values import NumericRelationRunCheck

    def run(revision, where):
        check = NumericRelationRunCheck.model_validate({
            "id": "sum",
            "title": "Selected sum",
            "definition_sha256": "d" * 64,
            "relation": {
                "left": "/total", "operator": "==",
                "right": {"sum_array": "/events", "item": "/amount", "where": where},
            },
            "observation": {"status": "observed", "value": {
                "total": 3, "events": [{"kind": None, "amount": 3}],
            }},
        })
        return ValueRun(revision=revision, checks=[check])

    selector = {"path": "/kind", "equals": None}
    base = run("base", selector)
    same = ValueRun.model_validate_json(run("head", selector).model_dump_json())
    assert merge_value_runs("patch", base, same).checks[0].head.status == "pass"
    alternate = run("head", {"path": "/kind", "equals": False})
    for head in (alternate, run("head", None)):
        assert compare_checks(merge_value_runs("patch", base, head).checks)["incomparable"] == ["sum"]


def test_numeric_relations_compare_consecutive_selected_items_and_locate_both():
    from marshal_core.review_values import NumericRelationCheck

    events = [
        {"kind": "read", "index": 1},
        {"kind": "note"},
        {"kind": "read", "index": 2},
    ]

    def check(label, rows):
        return NumericRelationCheck.model_validate(
            {
                "id": label,
                "title": label,
                "relation": {
                    "for_each": "/stream",
                    "where": {"path": "/kind", "equals": "read"},
                    "left": "/index",
                    "operator": ">=",
                    "right": "/index",
                    "compare_previous": True,
                },
                "base": {"status": "observed", "value": {"stream": events}},
                "head": {"status": "observed", "value": {"stream": rows}},
            }
        )

    report = compare_checks(
        evidence(
            [
                check("reordered", events[::-1]),
                check("one", events[:2]),
                check("missing", [events[0], events[1], {"kind": "read"}]),
                check("unknown-kind", [events[0], {}, events[2]]),
            ]
        ).checks
    )
    assert report["regressions"] == ["reordered", "missing", "unknown-kind"]
    assert (
        'at "/stream/2" with previous element "/stream/0"'
        in report["comparisons"][0]["head"]["evidence"]
    )
    assert "0 consecutive pairs among 1" in report["comparisons"][1]["head"]["evidence"]


def test_previous_relation_requires_a_collection_and_binds_to_the_rule():
    from marshal_core.review_values import NumericRelation, NumericRelationRunCheck

    with pytest.raises(ValueError, match="compare_previous requires for_each"):
        NumericRelation(left="/number", operator=">=", right="/number", compare_previous=True)

    def run(revision, compare_previous):
        return ValueRun(
            revision=revision,
            checks=[
                NumericRelationRunCheck(
                    id="range",
                    title="range",
                    definition_sha256="b" * 64,
                    relation=NumericRelation(
                        for_each="/segments",
                        left="/start",
                        operator=">=",
                        right="/end",
                        compare_previous=compare_previous,
                    ),
                    observation=ObservedValue(
                        value={"segments": [{"start": 1, "end": 2}, {"start": 2, "end": 3}]}
                    ),
                )
            ],
        )

    base = run("base", True)
    assert merge_value_runs("patch", base, run("head", True)).checks[0].head.status == "pass"
    drift = merge_value_runs("patch", base, run("head", False))
    assert compare_checks(drift.checks)["incomparable"] == ["range"]


def test_grouped_previous_relations_keep_predecessors_for_interleaved_groups():
    from marshal_core.review_values import NumericRelationCheck

    rows = [
        {"kind": "event", "request": "a", "rank": 0},
        {"kind": "event", "request": "b", "rank": 8},
        {"kind": "info"},
        {"kind": "event", "request": "a", "rank": 1},
        {"kind": "event", "request": "b", "rank": 9},
    ]

    def check(name, records):
        return NumericRelationCheck.model_validate(
            {
                "id": name,
                "title": name,
                "relation": {
                    "for_each": "/events",
                    "where": {"path": "/kind", "equals": "event"},
                    "left": "/rank",
                    "operator": ">=",
                    "right": "/rank",
                    "compare_previous": True,
                    "group_by": "/request",
                },
                "base": {"status": "observed", "value": {"events": rows}},
                "head": {"status": "observed", "value": {"events": records}},
            }
        )

    result = compare_checks(
        evidence(
            [
                check("interleaved", rows),
                check("out-of-order", [*rows[:3], {**rows[3], "rank": -1}, rows[4]]),
                check("missing-group", [*rows, {"kind": "event", "rank": 10}]),
                check("object-group", [*rows, {"kind": "event", "rank": 10, "request": {}}]),
                check(
                    "typed",
                    [
                        {"kind": "event", "rank": 10, "request": 1},
                        {"kind": "event", "rank": 1, "request": True},
                        {"kind": "event", "rank": 0, "request": None},
                    ],
                ),
            ]
        ).checks
    )
    assert result["regressions"] == ["out-of-order", "missing-group", "object-group"]
    assert (
        'at "/events/3" with previous element "/events/0"'
        in result["comparisons"][1]["head"]["evidence"]
    )
    assert 'scalar group key at "/events/5/request"' in result["comparisons"][2]["head"]["evidence"]
    assert (
        "2 consecutive pairs among 4 matching array elements across 2 groups"
        in (result["comparisons"][0]["head"]["evidence"])
    )
    assert "across 3 groups" in result["comparisons"][4]["head"]["evidence"]


def test_grouped_previous_policies_bind_to_the_comparison_definition():
    from marshal_core.review_values import NumericRelation, NumericRelationRunCheck

    with pytest.raises(ValueError, match="group_by requires compare_previous"):
        NumericRelation(for_each="/events", group_by="/session", left="", operator="==", right="")

    def run(rev, group):
        return ValueRun(
            revision=rev,
            checks=[
                NumericRelationRunCheck(
                    id="stream",
                    title="stream",
                    definition_sha256="e" * 64,
                    relation=NumericRelation(
                        for_each="/events",
                        compare_previous=True,
                        group_by=group,
                        left="/rank",
                        operator=">=",
                        right="/rank",
                    ),
                    observation=ObservedValue(
                        value={"events": [{"session": 1, "rank": 4}, {"session": 2, "rank": 1}]}
                    ),
                )
            ],
        )

    attached = run("base", "/session")
    assert (
        merge_value_runs("patch", attached, run("head", "/session")).checks[0].head.status == "pass"
    )
    assert compare_checks(merge_value_runs("patch", attached, run("head", None)).checks)[
        "incomparable"
    ] == ["stream"]
