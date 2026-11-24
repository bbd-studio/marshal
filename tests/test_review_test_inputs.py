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
