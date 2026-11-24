import json

import pytest

from marshal_core.cli import main
from marshal_core.review_test_inputs import (
    plan_test_input_pairs,
    plan_test_input_variants,
    plan_test_inputs,
)


def test_covers_individual_values_before_pairs_within_budget():
    result = plan_test_inputs(
        {
            "warmup": [[], ["completed"], ["timeout"], ["completed", "timeout"]],
            "measured_ms": [[125], [125, 250], [125, 250, 500]],
            "mode": ["batch"],
        },
        limit=4,
    )

    assert [row["warmup"] for row in result["cases"]] == [
        [],
        ["completed"],
        ["timeout"],
        ["completed", "timeout"],
    ]
    assert result["candidate_combinations"] == 12
    assert result["individual_values_covered"] == 8
    assert result["pairs_covered"] == 11


def test_deduplicates_json_objects_and_keeps_boolean_and_number_distinct():
    value = {"first": 1, "second": []}
    result = plan_test_inputs(
        {
            "shared": [value, {"second": [], "first": 1}],
            "typed": [True, 1],
        }
    )

    assert result["candidate_combinations"] == 2
    first, second = result["cases"]
    assert first["typed"] is True
    assert type(second["typed"]) is int
    first["shared"]["second"].append(1)
    assert second["shared"] == value == {"first": 1, "second": []}


def test_rejects_large_grid_and_invalid_values():
    with pytest.raises(ValueError, match="exceeds max_combinations"):
        plan_test_inputs({"one": list(range(100)), "two": list(range(100))})
    with pytest.raises(ValueError, match="invalid JSON test value"):
        plan_test_inputs({"input": [float("nan")]})


def test_isolates_each_null_and_reports_only_coverage_of_returned_rows():
    domain = {"partition": [False, None, True], "payload": ["false", "true", None], "rows": [1, 2]}

    result = plan_test_inputs(domain, limit=3, isolate_nulls=True)

    assert result["cases"] == [
        {"partition": False, "payload": "false", "rows": 1},
        {"partition": None, "payload": "false", "rows": 1},
        {"partition": False, "payload": None, "rows": 1},
    ]
    assert result["individual_values_covered"] == 5
    assert result["pairs_covered"] == 7
    assert plan_test_inputs(domain, limit=1, isolate_nulls=True)["cases"] == result["cases"][:1]


def test_cli_plans_inputs_without_provider_configuration(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("MARSHAL_API_KEY", raising=False)
    domain = tmp_path / "domain.json"
    domain.write_text('{"timeout": [null, 0, 1]}', encoding="utf-8")

    assert main(["plan-test-inputs", str(domain), "--limit", "2"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "cases": [{"timeout": None}, {"timeout": 0}],
        "individual_values_covered": 2,
        "pairs_covered": 0,
        "candidate_combinations": 3,
    }

    domain.write_text('{"partition":[false,null],"rows":[1,2]}', encoding="utf-8")
    assert main(["plan-test-inputs", str(domain), "--limit", "2", "--isolate-nulls"]) == 0
    assert json.loads(capsys.readouterr().out)["cases"] == [
        {"partition": False, "rows": 1},
        {"partition": None, "rows": 1},
    ]


def test_exclusions_match_all_fields_and_preserve_json_value_types():
    domain = {"mode": ["stream", "http"], "status": [True, 1, 2], "kind": ["request"]}
    result = plan_test_inputs(
        domain, exclude=[{"mode": "stream", "status": True, "kind": "request"}]
    )

    assert result["candidate_combinations"] == 5
    assert any(case["mode"] == "http" and case["status"] is True for case in result["cases"])
    assert any(
        case["mode"] == "stream" and type(case["status"]) is int and case["status"] == 1
        for case in result["cases"]
    )
    assert all(case["mode"] != "stream" or case["status"] is not True for case in result["cases"])


def test_null_isolation_uses_eligible_anchor_and_skips_excluded_variants():
    domain = {"mode": ["a", "b"], "value": [False, None], "label": [None, "tag"]}
    excluded = [{"mode": "a", "label": None}, {"mode": "a", "value": None}]
    result = plan_test_inputs(domain, limit=3, isolate_nulls=True, exclude=excluded)

    assert result["cases"][0] == {"mode": "a", "value": False, "label": "tag"}
    assert all(
        case["mode"] != "a" or (case["value"] is False and case["label"] == "tag")
        for case in result["cases"]
    )
    assert result["candidate_combinations"] == 5


def test_invalid_exclusions_fail_explicitly():
    domain = {"mode": ["a", "b"], "tag": ["one"]}
    for rules, message in (
        ([{}], "non-empty"),
        ([{"unknown": 1}], "unknown field"),
        ([{"mode": "c"}], "outside the domain"),
        ([{"tag": "one"}], "leave no test input"),
        ({"mode": "a"}, "must be an array"),
    ):
        with pytest.raises(ValueError, match=message):
            plan_test_inputs(domain, exclude=rules)


def test_cli_loads_exclusions_from_a_json_file(tmp_path, capsys):
    domain = tmp_path / "domain.json"
    domain.write_text('{"mode":["stream","http"],"status":[200,400]}', encoding="utf-8")
    rules = tmp_path / "exclusions.json"
    rules.write_text('[{"mode":"stream","status":400}]', encoding="utf-8")

    assert main(["plan-test-inputs", str(domain), "--exclude", str(rules)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["candidate_combinations"] == 3
    assert {tuple(case.values()) for case in result["cases"]} == {
        ("stream", 200),
        ("http", 200),
        ("http", 400),
    }


def test_priority_groups_reach_joint_numeric_endpoints_within_the_same_budget():
    domain = {
        "target": [1.0, 0.25, 0.0],
        "draw": [0.5, 0.0, 0.125],
        "earlier_rejected": [False, True],
        "draft": [0.5, 1.0],
    }
    priorities = [["target", "draw", "earlier_rejected"]]
    ordinary = plan_test_inputs(domain, limit=6)["cases"]
    selected = plan_test_inputs(domain, limit=6, priority_groups=priorities)["cases"]

    def exercises_zero_boundary(case):
        return case["target"] == case["draw"] == 0 and not case["earlier_rejected"]

    assert len(ordinary) == len(selected) == 6
    assert not any(map(exercises_zero_boundary, ordinary))
    assert any(map(exercises_zero_boundary, selected))

    blocked = {"target": 0.0, "draw": 0.0, "earlier_rejected": False}
    result = plan_test_inputs(domain, priority_groups=priorities, exclude=[blocked])
    assert not any(map(exercises_zero_boundary, result["cases"]))


def test_priority_group_validation_and_cli_file(tmp_path, capsys):
    domain = {"format": ["text", "json"], "size": [0, 9], "constant": [True]}
    with pytest.raises(ValueError, match="unknown fields"):
        plan_test_inputs(domain, priority_groups=[["size", "unknown"]])
    with pytest.raises(ValueError, match="two distinct"):
        plan_test_inputs(domain, priority_groups=[["size", "size"]])
    with pytest.raises(ValueError, match="groups must be distinct"):
        plan_test_inputs(domain, priority_groups=[["size", "format"], ["format", "size"]])
    path, groups_file = tmp_path / "domain.json", tmp_path / "groups.json"
    path.write_text(json.dumps(domain), encoding="utf-8")
    groups_file.write_text('[ ["format", "size", "constant"] ]', encoding="utf-8")
    assert main(["plan-test-inputs", str(path), "--priority-groups", str(groups_file)]) == 0
    assert json.loads(capsys.readouterr().out) == plan_test_inputs(
        domain,
        priority_groups=[["format", "size", "constant"]],
    )


def test_comparison_pairs_reach_effective_limit_with_an_overridden_legacy_limit():
    domain = {"minimum": [4, 2, 8], "modern": [16, 2, 8, None], "legacy": [16, 4, 8, None]}
    groups = [["minimum", "modern"], ["minimum", "legacy"]]
    target = {"minimum": 8, "modern": 8, "legacy": 4}
    baseline = plan_test_inputs(domain)["cases"]
    result = plan_test_inputs(domain, comparison_pairs=groups)["cases"]

    assert target not in baseline and target in result
    assert baseline[0] == result[0]
    assert len(result) == len(baseline) == 6


def test_nearest_eligible_numbers_use_a_constant_threshold_and_exclusions():
    domain = {"asked": [0, 5, 6, 9], "limit": [5]}
    thresholds = [["asked", "limit"]]
    result = plan_test_inputs(domain, limit=3, comparison_pairs=thresholds)
    assert [case["asked"] for case in result["cases"]] == [0, 5, 6]

    result = plan_test_inputs(domain, limit=3, comparison_pairs=thresholds, exclude=[{"asked": 6}])
    assert [case["asked"] for case in result["cases"]] == [0, 5, 9]

    threshold = 2**53
    large = {"asked": [0, threshold + 1, threshold, threshold + 2], "limit": [threshold]}
    result = plan_test_inputs(large, limit=3, comparison_pairs=thresholds)
    assert [case["asked"] for case in result["cases"]] == [0, threshold + 1, threshold]


def test_comparison_pair_validation_and_cli(tmp_path, capsys):
    domain = {"asked": [0, 3, 4], "limit": [3]}
    with pytest.raises(ValueError, match="exactly two distinct"):
        plan_test_inputs(domain, comparison_pairs=[["asked", "limit", "extra"]])
    with pytest.raises(ValueError, match="unknown fields"):
        plan_test_inputs(domain, comparison_pairs=[["asked", "other"]])
    with pytest.raises(ValueError, match="comparison pairs must be distinct"):
        plan_test_inputs(domain, comparison_pairs=[["asked", "limit"], ["limit", "asked"]])

    source, groups = tmp_path / "domain.json", tmp_path / "comparisons.json"
    source.write_text(json.dumps(domain), encoding="utf-8")
    groups.write_text('[["asked","limit"]]', encoding="utf-8")
    assert main(["plan-test-inputs", str(source), "--comparison-pairs", str(groups)]) == 0
    assert json.loads(capsys.readouterr().out) == plan_test_inputs(
        domain,
        comparison_pairs=[["asked", "limit"]],
    )


def test_paired_inputs_vary_exactly_one_field_and_copy_values():
    domain = {"form": [1, True], "context": [{"marker": [0]}, {"marker": [1]}]}
    plan = plan_test_input_pairs(domain, field="form", reference=1, candidate=True)
    assert plan["candidate_contexts"] == 2
    assert plan["input_executions"] == 4
    for pair in plan["pairs"]:
        assert type(pair["reference"]["form"]) is int
        assert pair["candidate"]["form"] is True
        assert pair["reference"]["context"] == pair["candidate"]["context"]
    plan["pairs"][0]["reference"]["context"]["marker"].append(2)
    assert plan["pairs"][0]["candidate"]["context"] == {"marker": [0]}
    assert domain["context"][0] == {"marker": [0]}


def test_paired_inputs_skip_contexts_when_either_variant_is_excluded():
    domain = {"mode": ["a", "b", "unused"], "size": [1, 2, 3, 4]}
    options = {"field": "mode", "reference": "a", "candidate": "b"}
    exclusions = [
        {"mode": "a", "size": 1},
        {"mode": "b", "size": 2},
        {"size": 3},
        {"mode": "unused"},
    ]
    assert plan_test_input_pairs(domain, **options, exclude=exclusions) == {
        "pairs": [{"reference": {"mode": "a", "size": 4}, "candidate": {"mode": "b", "size": 4}}],
        "candidate_contexts": 1,
        "input_executions": 2,
    }
    with pytest.raises(ValueError, match="no shared context"):
        plan_test_input_pairs(domain, **options, exclude=[{"mode": "b"}])
    with pytest.raises(ValueError, match="outside the domain"):
        plan_test_input_pairs(domain, **options, exclude=[{"mode": "unknown"}])


def test_paired_inputs_support_one_field_and_validate_variants():
    assert plan_test_input_pairs(
        {"mode": [None, False]}, field="mode", reference=None, candidate=False
    )["pairs"] == [
        {"reference": {"mode": None}, "candidate": {"mode": False}},
    ]
    with pytest.raises(ValueError, match="outside the domain"):
        plan_test_input_pairs({"mode": [False]}, field="mode", reference=False, candidate=0)
    with pytest.raises(ValueError, match="must be distinct"):
        plan_test_input_pairs({"mode": [False]}, field="mode", reference=False, candidate=False)


def test_plan_test_pairs_cli(tmp_path, capsys):
    domain = {"encoding": ["old", "new"], "size": [1, 2]}
    variants = {"field": "encoding", "reference": "old", "candidate": "new"}
    source, pair_file = tmp_path / "domain.json", tmp_path / "variants.json"
    source.write_text(json.dumps(domain), encoding="utf-8")
    pair_file.write_text(json.dumps(variants), encoding="utf-8")

    assert main(["plan-test-pairs", str(source), str(pair_file), "--limit", "1"]) == 0
    assert json.loads(capsys.readouterr().out) == plan_test_input_pairs(domain, **variants, limit=1)


def test_coordinated_variants_apply_exclusions_to_each_side():
    domain = {"old": [False, True], "new": [False, True], "context": [1, 2, 3]}
    left, right = {"old": True, "new": False}, {"old": False, "new": True}
    excluded = [
        {"old": True, "new": True},
        {"old": True, "new": False, "context": 1},
        {"old": False, "new": True, "context": 2},
    ]
    result = plan_test_input_variants(domain, reference=left, candidate=right, exclude=excluded)
    assert result == {
        "pairs": [{"reference": {**left, "context": 3}, "candidate": {**right, "context": 3}}],
        "candidate_contexts": 1,
        "input_executions": 2,
    }


def test_coordinated_variants_require_matching_fields_and_distinct_values():
    domain = {"old": [False, True], "new": [False, True]}
    with pytest.raises(ValueError, match="same non-empty set"):
        plan_test_input_variants(domain, reference={"old": True}, candidate={"new": True})
    with pytest.raises(ValueError, match="outside the domain"):
        plan_test_input_variants(domain, reference={"old": 1}, candidate={"old": False})
    with pytest.raises(ValueError, match="must be distinct"):
        plan_test_input_variants(domain, reference={"old": True}, candidate={"old": True})


def test_plan_test_pairs_cli_with_coordinated_variants(tmp_path, capsys):
    domain = {"old_flag": [False, True], "new_flag": [False, True], "size": [1, 2]}
    variants = {
        "reference": {"old_flag": True, "new_flag": False},
        "candidate": {"old_flag": False, "new_flag": True},
    }
    inputs, alternatives = tmp_path / "domain.json", tmp_path / "alternatives.json"
    inputs.write_text(json.dumps(domain), encoding="utf-8")
    alternatives.write_text(json.dumps(variants), encoding="utf-8")
    assert main(["plan-test-pairs", str(inputs), str(alternatives)]) == 0
    assert json.loads(capsys.readouterr().out) == plan_test_input_variants(domain, **variants)


def test_isolated_contexts_keep_peers_and_apply_both_variant_exclusions(tmp_path, capsys):
    domain = {
        "path": ["single", "batch"],
        "tokens": [[1], [2], []],
        "format": ["default", "compact"],
    }
    path = tmp_path / "domain.json"
    variants = tmp_path / "variants.json"
    targets = tmp_path / "isolation.json"
    path.write_text(json.dumps(domain))
    variants.write_text(json.dumps({"field": "path", "reference": "single", "candidate": "batch"}))
    targets.write_text(json.dumps({"tokens": [[]], "format": ["compact"]}))
    reference = {"field": "path", "reference": "single", "candidate": "batch"}
    isolation = {"tokens": [[]], "format": ["compact"]}

    assert (
        main(
            [
                "plan-test-pairs",
                str(path),
                str(variants),
                "--isolate-values",
                str(targets),
                "--limit",
                "2",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result == plan_test_input_pairs(domain, **reference, isolate_values=isolation, limit=2)
    assert [pair["reference"]["tokens"] for pair in result["pairs"]] == [[1], []]
    assert result["pairs"][1]["candidate"] == {"path": "batch", "tokens": [], "format": "default"}

    constrained = plan_test_input_pairs(
        domain,
        **reference,
        isolate_values=isolation,
        limit=2,
        exclude=[{"path": "batch", "tokens": [], "format": "default"}],
    )
    assert constrained["pairs"][1]["candidate"] == {
        "path": "batch",
        "tokens": [1],
        "format": "compact",
    }
    with pytest.raises(ValueError, match="unknown context field"):
        plan_test_input_pairs(domain, **reference, isolate_values={"path": ["batch"]})
    with pytest.raises(ValueError, match="outside the domain"):
        plan_test_input_pairs(domain, **reference, isolate_values={"tokens": [[3]]})


def test_isolation_counts_the_selected_boundary_and_then_continues_covering_values():
    domain = {"threshold": [10, 20, 0], "retry": [False, True]}
    result = plan_test_inputs(domain, isolate_values={"threshold": [0, 0]}, limit=3)
    assert result["cases"] == [
        {"threshold": 10, "retry": False},
        {"threshold": 0, "retry": False},
        {"threshold": 20, "retry": True},
    ]
    assert result["individual_values_covered"] == 5
    assert result["pairs_covered"] == 3


def test_numeric_boundaries_choose_nearest_eligible_values_on_each_side(tmp_path, capsys):
    domain = {"count": [2, 4, 6, 9, 10, 11, 12], "mode": ["fixed"]}
    path = tmp_path / "domain.json"
    targets = tmp_path / "boundaries.json"
    exclusions = tmp_path / "exclude.json"
    path.write_text(json.dumps(domain))
    targets.write_text(json.dumps({"count": [10]}))
    exclusions.write_text(json.dumps([{"count": 11}]))
    assert (
        main(
            [
                "plan-test-inputs",
                str(path),
                "--limit",
                "4",
                "--numeric-boundaries",
                str(targets),
                "--exclude",
                str(exclusions),
            ]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert [case["count"] for case in plan["cases"]] == [2, 10, 12, 9]
    assert plan["candidate_combinations"] == 6
    assert [case["count"] for case in plan_test_inputs(domain, limit=4)["cases"]] == [2, 4, 6, 9]


def test_numeric_boundaries_work_for_matched_contexts_without_crossing_exclusions():
    result = plan_test_input_pairs(
        {"path": ["new", "legacy"], "length": [1, 3, 8, 9, 10, 11, 12]},
        field="path",
        reference="new",
        candidate="legacy",
        numeric_boundaries={"length": [9.5]},
        exclude=[{"path": "legacy", "length": 10}],
        limit=3,
    )
    assert [pair["reference"]["length"] for pair in result["pairs"]] == [1, 11, 9]
    assert [pair["candidate"]["length"] for pair in result["pairs"]] == [1, 11, 9]
    assert result["input_executions"] == 6

    with pytest.raises(ValueError, match="unknown field"):
        plan_test_input_pairs(
            {"path": ["new", "legacy"]},
            field="path",
            reference="new",
            candidate="legacy",
            numeric_boundaries={"path": [0]},
        )


@pytest.mark.parametrize("cutoff", [True, None, "4", float("nan"), float("inf")])
def test_numeric_boundary_requires_finite_real_numbers(cutoff):
    with pytest.raises(ValueError, match="thresholds must be finite numbers"):
        plan_test_inputs({"count": [0, 1]}, numeric_boundaries={"count": [cutoff]})


def test_integer_boundary_ranges_extend_only_to_declared_neighbors(tmp_path, capsys):
    source = tmp_path / "domain.json"
    boundaries = tmp_path / "cutoffs.json"
    ranges = tmp_path / "ranges.json"
    source.write_text('{"count":[8,4]}')
    boundaries.write_text('{"count":[0]}')
    ranges.write_text('{"count":[0,9]}')
    assert (
        main(
            [
                "plan-test-inputs",
                str(source),
                "--numeric-boundaries",
                str(boundaries),
                "--integer-boundary-ranges",
                str(ranges),
                "--limit",
                "3",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert [row["count"] for row in result["cases"]] == [8, 0, 1]
    assert result["candidate_combinations"] == 4
    domain = {"count": [1, 7]}
    plan = plan_test_inputs(
        domain,
        numeric_boundaries={"count": [3.5]},
        integer_boundary_ranges={"count": [1, 7]},
        limit=4,
    )
    assert {row["count"] for row in plan["cases"]} == {1, 3, 4, 7}
    assert domain == {"count": [1, 7]}


def test_integer_neighbors_honor_pair_exclusions_and_combination_limits():
    domain = {"length": [1, 7], "path": ["old", "new"]}
    result = plan_test_input_pairs(
        domain,
        field="path",
        reference="old",
        candidate="new",
        limit=3,
        numeric_boundaries={"length": [4]},
        integer_boundary_ranges={"length": [1, 7]},
        exclude=[{"length": 4, "path": "new"}],
    )
    assert result["input_executions"] == 6
    assert {pair["reference"]["length"] for pair in result["pairs"]} == {1, 3, 5}
    assert all(
        pair["candidate"]["length"] == pair["reference"]["length"] for pair in result["pairs"]
    )
    with pytest.raises(ValueError, match="exceeds max_combinations"):
        plan_test_inputs(
            {"length": [1, 7]},
            numeric_boundaries={"length": [4]},
            integer_boundary_ranges={"length": [1, 7]},
            max_combinations=4,
        )


def test_integer_boundaries_validate_input_domains_and_ranges():
    with pytest.raises(ValueError, match="requires a numeric cutoff"):
        plan_test_inputs({"count": [1]}, integer_boundary_ranges={"count": [0, 2]})
    with pytest.raises(ValueError, match="inclusive"):
        plan_test_inputs(
            {"count": [1]},
            numeric_boundaries={"count": [0]},
            integer_boundary_ranges={"count": [2, 1]},
        )
    for values in ([1, 4], [1, 1.0], [1, True]):
        with pytest.raises(ValueError, match="must be integers within"):
            plan_test_inputs(
                {"count": values},
                numeric_boundaries={"count": [0]},
                integer_boundary_ranges={"count": [0, 2]},
            )
    capped = plan_test_inputs(
        {"count": [1]},
        numeric_boundaries={"count": [10]},
        integer_boundary_ranges={"count": [0, 5]},
    )
    assert capped["cases"] == [{"count": 1}]


def test_paired_comparisons_prioritize_only_mutually_eligible_nearby_contexts(tmp_path, capsys):
    domain = {"path": ["reference", "candidate"], "n": [2, 4, 9, 10, 11, 12], "limit": [10]}
    variant = {"field": "path", "reference": "reference", "candidate": "candidate"}
    exclusions = [{"path": "candidate", "n": 11}]
    nearby = [["n", "limit"]]
    files = [tmp_path / f"{i}.json" for i in range(4)]
    for file, config in zip(files, [domain, variant, exclusions, nearby]):
        file.write_text(json.dumps(config))
    assert (
        main(
            [
                "plan-test-pairs",
                str(files[0]),
                str(files[1]),
                "--limit",
                "3",
                "--exclude",
                str(files[2]),
                "--comparison-pairs",
                str(files[3]),
            ]
        )
        == 0
    )
    planned = json.loads(capsys.readouterr().out)
    assert planned == plan_test_input_pairs(
        domain, **variant, comparison_pairs=nearby, exclude=exclusions, limit=3
    )
    assert planned["candidate_contexts"] == 5
    assert planned["input_executions"] == 6
    assert [pair["reference"]["n"] for pair in planned["pairs"]] == [2, 10, 12]
    assert all(pair["reference"]["n"] == pair["candidate"]["n"] for pair in planned["pairs"])


def test_paired_numeric_comparisons_require_two_shared_fields():
    with pytest.raises(ValueError, match="unknown fields"):
        plan_test_input_variants(
            {"old": [1, 2], "new": [1, 2], "shared": [5, 6]},
            reference={"old": 1, "new": 2},
            candidate={"old": 2, "new": 1},
            comparison_pairs=[["old", "shared"]],
        )
    with pytest.raises(ValueError, match="unknown fields"):
        plan_test_input_pairs(
            {"path": ["a", "b"]},
            field="path",
            reference="a",
            candidate="b",
            comparison_pairs=[["path", "size"]],
        )


def test_integer_ranges_use_original_peer_values_without_cascading():
    result = plan_test_inputs(
        {"size": [3], "limit": [7]},
        comparison_pairs=[["size", "limit"]],
        integer_boundary_ranges={"size": [0, 10], "limit": [0, 10]},
        limit=20,
    )
    assert result["candidate_combinations"] == 16
    assert {row["size"] for row in result["cases"]} == {3, 6, 7, 8}
    assert {row["limit"] for row in result["cases"]} == {2, 3, 4, 7}
    with pytest.raises(ValueError, match="exceeds max_combinations"):
        plan_test_inputs(
            {"size": [3], "limit": [7]},
            comparison_pairs=[["size", "limit"]],
            integer_boundary_ranges={"size": [0, 10], "limit": [0, 10]},
            max_combinations=15,
        )


def test_integer_ranges_use_fractional_peers_and_keep_unbounded_fields_unchanged():
    result = plan_test_inputs(
        {"size": [1], "limit": [3.5, None]},
        comparison_pairs=[["size", "limit"]],
        integer_boundary_ranges={"size": [1, 10]},
        limit=10,
    )
    assert {row["size"] for row in result["cases"]} == {1, 3, 4}
    assert {row["limit"] for row in result["cases"]} == {3.5, None}
    with pytest.raises(ValueError, match="requires a numeric cutoff or comparison peer"):
        plan_test_inputs(
            {"size": [1], "limit": [None, False]},
            comparison_pairs=[["size", "limit"]],
            integer_boundary_ranges={"size": [1, 10]},
        )


def test_paired_generated_peer_contexts_honor_exclusions_from_either_side():
    result = plan_test_input_pairs(
        {"path": ["old", "new"], "size": [2], "cap": [7]},
        field="path",
        reference="old",
        candidate="new",
        comparison_pairs=[["size", "cap"]],
        integer_boundary_ranges={"size": [0, 8]},
        exclude=[{"path": "new", "size": 7}, {"path": "old", "size": 8}],
        limit=4,
    )
    assert result["candidate_contexts"] == 2
    assert [pair["reference"]["size"] for pair in result["pairs"]] == [2, 6]
    assert all(pair["reference"]["size"] == pair["candidate"]["size"] for pair in result["pairs"])


def test_pair_omission_is_distinct_from_null_in_the_cli_and_exclusions(tmp_path, capsys):
    domain = {"limit": [None, 8], "source": ["direct", "batch"]}
    variants = {"reference": {}, "candidate": {"limit": None}}
    config = tmp_path / "domain.json"
    variant = tmp_path / "variants.json"
    exclude = tmp_path / "exclusions.json"
    config.write_text(json.dumps(domain))
    variant.write_text(json.dumps(variants))
    exclude.write_text(json.dumps([{"source": "direct", "limit": None}]))
    assert (
        main(
            [
                "plan-test-pairs",
                str(config),
                str(variant),
                "--allow-omission",
                "--exclude",
                str(exclude),
            ]
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["candidate_contexts"] == 1
    assert output["pairs"] == [
        {"reference": {"source": "batch"}, "candidate": {"limit": None, "source": "batch"}}
    ]
    with pytest.raises(ValueError, match="same non-empty set"):
        plan_test_input_variants(domain, **variants)

    different = plan_test_input_variants(
        domain,
        reference={},
        candidate={"limit": 8},
        allow_omission=True,
        exclude=[{"source": "direct", "limit": None}],
    )
    assert different["candidate_contexts"] == 2
    assert all("limit" not in pair["reference"] for pair in different["pairs"])


def test_coordinated_omission_pairs_bind_the_union_of_variant_fields():
    result = plan_test_input_variants(
        {"old": [None], "new": ["explicit"]},
        reference={"old": None},
        candidate={"new": "explicit"},
        allow_omission=True,
    )
    assert result["pairs"] == [{"reference": {"old": None}, "candidate": {"new": "explicit"}}]
    no_context = plan_test_input_variants(
        {"old": [None]},
        reference={},
        candidate={"old": None},
        allow_omission=True,
    )
    assert no_context["input_executions"] == 2
    assert no_context["pairs"] == [{"reference": {}, "candidate": {"old": None}}]
    with pytest.raises(ValueError, match="unknown fields"):
        plan_test_input_variants(
            {"old": [None], "shared": [0, 1]},
            reference={},
            candidate={"old": None},
            allow_omission=True,
            comparison_pairs=[["shared", "old"]],
        )


def test_priority_cases_keep_joint_values_and_find_nearest_eligible_context():
    domain = {
        "mode": ["auto", "manual"],
        "cache": [True, False],
        "format": ["native", "portable"],
        "trace": [False, True],
    }
    priority = [
        {"mode": "auto"},
        {"mode": "manual", "cache": True},
        {"mode": "manual", "cache": False},
        {"mode": "manual", "cache": False, "format": "portable"},
    ]
    result = plan_test_inputs(
        domain,
        limit=2,
        priority_cases=priority,
        exclude=[
            {"mode": "manual", "cache": True},
            {"mode": "manual", "cache": False, "format": "native"},
        ],
    )
    assert result["cases"] == [
        {"mode": "auto", "cache": True, "format": "native", "trace": False},
        {"mode": "manual", "cache": False, "format": "portable", "trace": False},
    ]
    with pytest.raises(ValueError, match="priority case value is outside the domain"):
        plan_test_inputs(domain, priority_cases=[{"cache": 1}])


def test_continue_test_inputs_selects_untried_unverified_targets(tmp_path, capsys):
    from marshal_core.review_test_inputs import continue_priority_inputs
    from marshal_core.cli import main

    domain = {"right": [False, True], "left": [False, True], "size": [0, 1]}
    targets = [{"left": True}, {"right": True}]
    nominal = {"right": False, "left": False, "size": 0}
    packed = {"right": True, "left": True, "size": 0}
    observations = [{"input": nominal, "verified": []}, {"input": packed, "verified": [0]}]
    selected = {"right": True, "left": False, "size": 0}
    result = {"cases": [selected], "unverified_priority_cases": [1],
              "unavailable_priority_cases": []}
    assert continue_priority_inputs(domain, priority_cases=targets, observations=observations) == result
    paths = [tmp_path / name for name in ("domain.json", "targets.json", "observations.json")]
    for path, value in zip(paths, (domain, targets, observations), strict=True):
        path.write_text(json.dumps(value))
    assert main(["continue-test-inputs", str(paths[0]), "--priority-cases", str(paths[1]),
                 "--observations", str(paths[2])]) == 0
    assert json.loads(capsys.readouterr().out) == result

    observations.append({"input": selected, "verified": [1]})
    assert continue_priority_inputs(domain, priority_cases=targets, observations=observations) == {
        "cases": [], "unverified_priority_cases": [], "unavailable_priority_cases": [],
    }


def test_continue_test_inputs_retry_only_eligible_targets_on_an_exact_input():
    from marshal_core.review_test_inputs import continue_priority_inputs

    domain = {"left": [False, True], "right": [False, True]}
    targets = [{"left": True}, {"left": True, "right": True}, {"right": True}]
    used = {"left": True, "right": True}
    observations = [{"input": used, "verified": [0], "retry": [1]}]
    report = continue_priority_inputs(domain, priority_cases=targets, observations=observations, limit=2)
    assert report["cases"] == [{"left": False, "right": True}, used]
    assert report["retries"] == [{"input": used, "priority_cases": [1]}]
    assert report["unverified_priority_cases"] == [1, 2]
    with pytest.raises(ValueError, match="cannot be both verified"):
        continue_priority_inputs(domain, priority_cases=targets,
                                 observations=[{"input": used, "verified": [0], "retry": [0]}])


def test_continue_test_inputs_rejects_mismatched_feedback_and_reports_exhaustion():
    from marshal_core.review_test_inputs import continue_priority_inputs

    domain = {"value": [False, 0, 1]}
    targets = [{"value": 0}, {"value": 1}]
    observations = [{"input": {"value": False}, "verified": [0]}]
    with pytest.raises(ValueError, match="does not match verified priority case 0"):
        continue_priority_inputs(domain, priority_cases=targets, observations=observations)
    result = continue_priority_inputs(
        domain, priority_cases=targets, observations=[{"input": {"value": 0}, "verified": []}],
        exclude=[{"value": 1}],
    )
    assert result == {"cases": [], "unverified_priority_cases": [0, 1],
                      "unavailable_priority_cases": [0, 1]}


def test_pack_priority_cases_keeps_nominal_and_respects_exclusions():
    from marshal_core.review_test_inputs import plan_test_input_pairs

    domain = {"right": [False, True], "left": [False, True], "operation": ["one", "two"]}
    targets = [{"left": True}, {"right": True}, {"left": True}]
    ordinary = plan_test_inputs(domain, limit=2, priority_cases=targets)["cases"]
    packed = plan_test_inputs(domain, limit=2, priority_cases=targets, pack_priority_cases=True)["cases"]
    nominal = {"right": False, "left": False, "operation": "one"}
    assert ordinary == [nominal, {**nominal, "left": True}]
    assert packed == [nominal, {**nominal, "left": True, "right": True}]
    excluded = plan_test_inputs(
        domain, limit=3, priority_cases=targets, pack_priority_cases=True,
        exclude=[{"left": True, "right": True}],
    )
    assert excluded["cases"] == [nominal, {**nominal, "left": True}, {**nominal, "right": True}]
    paired = plan_test_input_pairs(
        domain, field="operation", reference="one", candidate="two", limit=2,
        priority_cases=targets, pack_priority_cases=True,
    )
    assert paired["pairs"] == [
        {"reference": row, "candidate": {**row, "operation": "two"}} for row in packed
    ]


def test_priority_cases_precede_null_isolation_without_stealing_the_normal_case():
    domain = {"mode": ["auto", "manual"], "window": [True, False], "label": ["x", None]}
    result = plan_test_inputs(
        domain,
        limit=3,
        priority_cases=[{"mode": "manual", "window": True}],
        isolate_nulls=True,
    )
    assert result["cases"] == [
        {"mode": "auto", "window": True, "label": "x"},
        {"mode": "manual", "window": True, "label": "x"},
        {"mode": "auto", "window": True, "label": None},
    ]


def test_priority_cases_work_in_paired_cli_with_common_exclusions(tmp_path, capsys):
    domain = {"path": ["one", "batch"], "mode": ["safe", "fast"], "store": [True, False]}
    variant = {"field": "path", "reference": "one", "candidate": "batch"}
    settings = {
        "domain": domain,
        "variant": variant,
        "targets": [{"mode": "fast"}],
        "exclude": [{"path": "batch", "mode": "fast", "store": True}],
    }
    for key, value in settings.items():
        (tmp_path / key).write_text(json.dumps(value))
    assert (
        main(
            [
                "plan-test-pairs",
                str(tmp_path / "domain"),
                str(tmp_path / "variant"),
                "--limit",
                "2",
                "--priority-cases",
                str(tmp_path / "targets"),
                "--exclude",
                str(tmp_path / "exclude"),
            ]
        )
        == 0
    )
    pairs = json.loads(capsys.readouterr().out)["pairs"]
    assert pairs[1] == {
        "reference": {"path": "one", "mode": "fast", "store": False},
        "candidate": {"path": "batch", "mode": "fast", "store": False},
    }
    with pytest.raises(ValueError, match="priority case references unknown field"):
        plan_test_input_pairs(domain, **variant, priority_cases=[{"path": "batch"}])
