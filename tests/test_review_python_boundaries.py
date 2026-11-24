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


def test_comparison_pairs_accept_chains_lengths_and_attribute_paths(tmp_path, capsys):
    from marshal_core.review_python_boundaries import python_numeric_comparison_pairs

    code = """
class Rules:
    def choose(self, items, low, cap):
        if low < len(items) <= cap:
            return True
        if self.limit > len(items):
            return True
        if cap >= len(items):
            return True
        if low is not cap:
            return False
        if cap - 1 > low:
            return False
        return low < low
"""
    mapping = {"size": "len(items)", "lo": "low", "ceiling": "cap", "limit": "self.limit"}
    expected = [["ceiling", "size"], ["limit", "size"], ["lo", "size"]]
    assert python_numeric_comparison_pairs(code, "Rules.choose", mapping) == expected
    source, fields = tmp_path / "src.py", tmp_path / "fields.json"
    source.write_text(code)
    fields.write_text(json.dumps(mapping))
    assert (
        main(["python-boundaries", str(source), "Rules.choose", str(fields), "--comparison-pairs"])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == expected


def test_comparison_pairs_skip_rebound_parameters_and_other_scopes():
    from marshal_core.review_python_boundaries import python_numeric_comparison_pairs

    source = """
def choose(amount, capacity, heads, ceiling):
    if conditional():
        amount = 0
    def wrapper():
        return heads < amount
    try:
        pass
    except RuntimeError as ceiling:
        return ceiling
    local = get_limit()
    return amount < capacity and heads < ceiling and local <= capacity
"""
    bindings = {
        "size": "amount",
        "capacity": "capacity",
        "heads": "heads",
        "ceiling": "ceiling",
        "runtime_limit": "local",
    }
    assert python_numeric_comparison_pairs(source, "choose", bindings) == [
        ["capacity", "runtime_limit"]
    ]


def test_fallbacks_offer_zero_for_nonfinal_operands_and_lookup_lengths():
    source = """
def choose(count, tail, first, opts):
    count = count or 10
    budget = opts.get("tokens") or first or tail
    config = opts.pop("processor", None) or {}
    final = another or tail
    return budget, config, final, count
"""
    fields = {
        "rounds": "count",
        "last": "tail",
        "backup": "first",
        "tokens": 'opts.get("tokens")',
        "processor_items": "len(opts.pop('processor', None))",
    }
    assert python_numeric_boundaries(source, "choose", fields) == {
        "backup": [0],
        "processor_items": [0],
        "rounds": [0],
        "tokens": [0],
    }


def test_lookup_bindings_require_literal_keys_and_a_simple_receiver():
    source = "def f(data, key): return data.get(key) or 12"
    for binding in ("data.get(key)", "data.pop('x', other())", "call().get('x')"):
        with pytest.raises(ValueError, match="literal-key"):
            python_numeric_boundaries(source, "f", {"values": binding})
