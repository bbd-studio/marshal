import json

import pytest

from marshal_core.cli import main
from marshal_core.review_python_boundaries import python_numeric_boundaries
from marshal_core.review_test_inputs import plan_test_inputs


def test_literal_numeric_and_sequence_cutoffs_are_found_without_executing_source():
    code = """
raise Exception('The source should never run')

class Demo:
    async def choose(self, items, total, flag):
        if -2 < total <= 5.5 and flag:
            return items[-3]
        if (+8 <= total or not self.pending) and items is not None:
            return self.pending[4]
        attempted = [total > 99 for total in items]
        def inner(total):
            return total > 77
        return 1e999 > total
"""
    assert python_numeric_boundaries(
        code,
        "Demo.choose",
        {"count": "total", "items": "len(items)", "pending": "len(self.pending)"},
    ) == {"count": [-2, 5.5, 8], "items": [0, 2], "pending": [0, 4]}


def test_source_cutoffs_feed_the_integer_boundary_planner(tmp_path, capsys):
    source, field_map = tmp_path / "source.py", tmp_path / "fields.json"
    source.write_text("def repeat(count, dynamic):\n    return count > 4 and count != dynamic\n")
    field_map.write_text(json.dumps({"samples": "count", "unknown": "dynamic"}))
    assert main(["python-boundaries", str(source), "repeat", str(field_map)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {"samples": [4]}
    plan = plan_test_inputs(
        {"samples": [1, 9]},
        numeric_boundaries=result,
        integer_boundary_ranges={"samples": [1, 9]},
        limit=3,
    )
    assert [row["samples"] for row in plan["cases"]] == [1, 4, 5]


def test_source_cutoff_validation_and_ambiguous_bodies():
    with pytest.raises(ValueError, match="expected exactly one definition"):
        python_numeric_boundaries("def f(): pass\ndef f(): pass", "f", {"x": "x"})
    with pytest.raises(ValueError, match="invalid Python syntax"):
        python_numeric_boundaries("def f(]", "f", {"x": "x"})
    for expression in ("x + 1", "fetch()", "len(x, 2)", "x[0]"):
        with pytest.raises(ValueError, match="names, attributes"):
            python_numeric_boundaries("def f(x): return 0", "f", {"x": expression})
    assert (
        python_numeric_boundaries(
            "def f(x):\n    if x == True or x is not None: return x",
            "f",
            {"count": "x"},
        )
        == {}
    )
