import json

import pytest

from marshal_core.cli import main
from marshal_core.review_test_inputs import plan_test_inputs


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
