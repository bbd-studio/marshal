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


def test_string_input_hints_preserve_order_and_accept_literal_key_bindings(tmp_path, capsys):
    from marshal_core.review_python_boundaries import python_string_inputs

    source = """
class Renderer:
    def render(self, options, entry):
        if entry["type"] in ("video", "image", "video", 7):
            return "output"
        if "value" == options.get("kind"):
            return "output"
        if entry["type"] not in {"text", "file"} or entry["type"] != "audio":
            return "output"
        if entry["type"] in "substring" or entry["type"] < "order":
            return "output"
        def unrelated():
            return entry["type"] == "nested"
"""
    fields = {"block": 'entry["type"]', "kind": "options.get('kind')"}
    expected = {"block": ["video", "image", "text", "file", "audio"], "kind": ["value"]}
    assert python_string_inputs(source, "Renderer.render", fields) == expected

    path = tmp_path / "source.py"
    path.write_text(source)
    bindings = tmp_path / "fields.json"
    bindings.write_text(json.dumps(fields))
    assert (
        main(["python-boundaries", str(path), "Renderer.render", str(bindings), "--string-inputs"])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == expected


def test_null_hints_cover_defaults_class_fields_and_top_level_unions(tmp_path, capsys):
    from marshal_core.review_python_boundaries import python_null_inputs

    source = """
class Config:
    count: int | None = 16
    optional: 'typing.Optional[float]'
    nested: list[int | None]
    meta: dict[str, typing.Optional[int]]
    from_field: str = dataclasses.field(default=None)
    strict: int = 4

def process(required, nullable: int | None, /, retry=None, *, timeout, positional: typing.Union[int, None]):
    if required is not None:
        pass
    def inner():
        return timeout is None
    return nullable

class Other:
    def apply(self):
        return self.options.get("mode") is None
"""
    assert python_null_inputs(
        source,
        "Config",
        {
            "tokens": "count",
            "decimal": "optional",
            "inside-list": "nested",
            "mapping": "meta",
            "default": "from_field",
            "strict": "strict",
        },
    ) == {"decimal": [None], "default": [None], "tokens": [None]}
    assert python_null_inputs(
        source,
        "process",
        {
            "r": "required",
            "n": "nullable",
            "fallback": "retry",
            "noise": "timeout",
            "p": "positional",
        },
    ) == {"fallback": [None], "n": [None], "p": [None], "r": [None]}
    assert python_null_inputs(source, "Other.apply", {"mode": 'self.options.get("mode")'}) == {
        "mode": [None]
    }

    path, bindings = tmp_path / "source.py", tmp_path / "fields.json"
    path.write_text(source)
    bindings.write_text('{"tokens":"count","strict":"strict"}')
    assert main(["python-boundaries", str(path), "Config", str(bindings), "--null-inputs"]) == 0
    assert json.loads(capsys.readouterr().out) == {"tokens": [None]}


def test_null_hints_run_no_imports_and_work_with_declared_plan_values():
    from marshal_core.review_python_boundaries import python_null_inputs

    source = """
raise RuntimeError("source must not run")
def choose(value='default', *, num=None, expected: typing.Literal[42] = 42):
    return value, num, expected
"""
    hints = python_null_inputs(source, "choose", {"num": "num", "other": "expected"})
    assert hints == {"num": [None]}
    domain = {"metadata": [True, None], "num": [2, 4, None]}
    assert plan_test_inputs(domain, limit=2, isolate_values=hints)["cases"] == [
        {"metadata": True, "num": 2},
        {"metadata": True, "num": None},
    ]
    assert plan_test_inputs(domain, limit=2, isolate_nulls=True)["cases"][-1] == {
        "metadata": None,
        "num": 2,
    }


def test_extrema_comparison_pairs_include_bound_compound_operands(tmp_path, capsys):
    from marshal_core.review_python_boundaries import python_numeric_comparison_pairs

    source = """
def limits(state, budget, other):
    width = max(state.seed + max(state.hit, state.cache), budget)
    lower = min(budget, other)
    return width if budget > other else lower
"""
    fields = {"tracked": "state.seed + max(state.hit, state.cache)", "budget": "budget", "other": "other"}
    expected = [["budget", "other"], ["budget", "tracked"]]
    assert python_numeric_comparison_pairs(source, "limits", fields, include_extrema=True) == expected
    replaced = source.replace("    width", "    state = replace(state)\n    width")
    assert python_numeric_comparison_pairs(replaced, "limits", fields, include_extrema=True) == [
        ["budget", "other"],
    ]
    path, bindings = tmp_path / "source.py", tmp_path / "bindings.json"
    path.write_text(source)
    bindings.write_text(json.dumps(fields))
    assert main(["python-boundaries", str(path), "limits", str(bindings),
                 "--extrema-comparison-pairs"]) == 0
    assert json.loads(capsys.readouterr().out) == expected


def test_extrema_comparison_pairs_ignore_shadowed_and_keyed_calls():
    from marshal_core.review_python_boundaries import python_numeric_comparison_pairs

    source = '''
from library import min
def compare(a, b, max):
    return min(a, b), max(a, b)
def keyed(a, b):
    return max(a, b, key=lambda entry: entry)
'''
    fields = {"a": "a", "b": "b"}
    assert python_numeric_comparison_pairs(source, "compare", fields, include_extrema=True) == []
    assert python_numeric_comparison_pairs(source, "keyed", fields, include_extrema=True) == []


def test_mapping_null_hints_are_bound_to_the_selected_function(tmp_path, capsys):
    from marshal_core.review_python_boundaries import python_mapping_null_inputs

    source = """
raise RuntimeError("source must not run")
class Parser:
    def read(self, options, key):
        opts = options.get("stream", {}).get("enabled")
        if "tools" in options and "cache" not in options:
            return options.get("limit", -1)
        def nested():
            return options.get("hidden", {})
        return options.get(key, 0), options.get("absent", None), options.get("dynamic", default())
"""
    fields = {
        "stream": 'options["stream"]', "tools": 'options.get("tools")',
        "limit": 'options["limit"]',
        "cached": 'options["cache"]', "hidden": 'options["hidden"]',
        "absent": 'options["absent"]', "dynamic": 'options["dynamic"]',
        "other": 'different["stream"]',
    }
    result = {"cached": [None], "limit": [None], "stream": [None], "tools": [None]}
    assert python_mapping_null_inputs(source, "Parser.read", fields) == result
    path, binding = tmp_path / "source.py", tmp_path / "bindings.json"
    path.write_text(source)
    binding.write_text(json.dumps(fields))
    assert main(["python-boundaries", str(path), "Parser.read", str(binding),
                 "--mapping-null-inputs"]) == 0
    assert json.loads(capsys.readouterr().out) == result


def test_mapping_null_variants_keep_context_fixed_and_share_the_pair_budget(tmp_path, capsys):
    from marshal_core.review_python_boundaries import python_mapping_null_variants

    source = """
def read(config, peer):
    if "alpha" in config:
        return config["alpha"]
    return config.get("beta", {}) or config.get("unlisted", 5)
"""
    fields = {"alpha": "config['alpha']", "beta": "config['beta']", "unlisted": "config['unlisted']"}
    domain = {"beta": [False, None], "alpha": [0, None], "unlisted": [5], "peer": ["a", "b"]}
    result = python_mapping_null_variants(source, "read", fields, domain, limit=3)
    assert result == {
        "eligible_fields": ["beta", "alpha"],
        "pairs": [
            {"field": "beta", "reference": {"alpha": 0, "unlisted": 5, "peer": "a"},
             "candidate": {"beta": None, "alpha": 0, "unlisted": 5, "peer": "a"}},
            {"field": "alpha", "reference": {"beta": False, "unlisted": 5, "peer": "a"},
             "candidate": {"beta": False, "alpha": None, "unlisted": 5, "peer": "a"}},
            {"field": "beta", "reference": {"alpha": None, "unlisted": 5, "peer": "b"},
             "candidate": {"beta": None, "alpha": None, "unlisted": 5, "peer": "b"}},
        ],
    }
    src_path, bind_path, domain_path = (tmp_path / item for item in ("source.py", "fields.json", "domain.json"))
    src_path.write_text(source)
    bind_path.write_text(json.dumps(fields))
    domain_path.write_text(json.dumps(domain))
    assert main(["python-mapping-null-variants", str(src_path), "read", str(bind_path),
                 str(domain_path), "--limit", "1"]) == 0
    assert json.loads(capsys.readouterr().out) == {**result, "pairs": result["pairs"][:1]}


def test_falsy_hints_keep_declared_json_types_and_stay_on_bound_truthiness(tmp_path, capsys):
    from marshal_core.review_python_boundaries import python_falsy_inputs

    source = """
raise RuntimeError("never execute")
def run(user, items, limit, suffix):
    if items and not user.get("enabled", True):
        return limit or user["prefix"] or suffix
    return limit == 1
"""
    fields = {
        "count": "len(items)", "enabled": 'user.get("enabled", True)', "limit": "limit",
        "prefix": 'user["prefix"]', "suffix": "suffix",
    }
    domain = {
        "count": [2, 0], "enabled": [True, False],
        "limit": [3, 0, False, None], "prefix": [["x"], [], {}, ""], "suffix": ["fallback", ""],
    }
    expected = {"count": [0], "enabled": [False], "limit": [0, False, None],
                "prefix": [[], {}, ""]}
    assert json.dumps(python_falsy_inputs(source, "run", fields, domain)) == json.dumps(expected)
    body, bindings, data = (tmp_path / path for path in ("source.py", "fields.json", "domain.json"))
    body.write_text(source)
    bindings.write_text(json.dumps(fields))
    data.write_text(json.dumps(domain))
    assert main(["python-boundaries", str(body), "run", str(bindings),
                 "--falsy-inputs", "--input-domain", str(data)]) == 0
    assert json.dumps(json.loads(capsys.readouterr().out)) == json.dumps(expected)


def test_default_variants_preserve_null_and_falsy_literals_and_skip_unsupported_defaults(
    tmp_path, capsys
):
    from marshal_core.review_python_boundaries import python_default_variants
    from marshal_core.review_test_inputs import plan_test_input_variants

    base = """
class Engine:
    async def setup(self, positional=1, /, mode="old", limit=-1, *, enabled=False, custom=load()):
        pass
"""
    head = base.replace(
        'positional=1, /, mode="old", limit=-1, *, enabled=False, custom=load()',
        'positional=2, /, mode="new", limit=None, *, enabled=0, custom=None, added=4',
    )
    changes = python_default_variants(base, head, "Engine.setup")
    assert [entry["parameter"] for entry in changes] == ["mode", "limit", "enabled"]
    assert changes[1] == {
        "parameter": "limit",
        "base_default": -1,
        "head_default": None,
        "variants": {"reference": {}, "candidate": {"limit": -1}},
    }
    assert changes[2]["base_default"] is False
    assert type(changes[2]["head_default"]) is int
    reverse = python_default_variants(head, base, "Engine.setup")
    result = plan_test_input_variants(
        {"limit": [None, -1], "peer": ["ok"]}, **reverse[1]["variants"], allow_omission=True
    )
    assert result["pairs"] == [
        {"reference": {"peer": "ok"}, "candidate": {"limit": None, "peer": "ok"}}
    ]

    first, second = tmp_path / "base.py", tmp_path / "head.py"
    first.write_text(base)
    second.write_text(head)
    assert main(["python-default-variants", str(first), str(second), "Engine.setup"]) == 0
    assert json.loads(capsys.readouterr().out) == changes


def test_default_variants_skip_required_and_runtime_default_values():
    from marshal_core.review_python_boundaries import python_default_variants

    base = 'def f(*, introduced, removed=1, flag="x", number=-0.0): ...'
    head = "def f(*, introduced=2, removed, flag=DEFAULT, number=0.0): ..."
    assert python_default_variants(base, head, "f") == [
        {
            "parameter": "number",
            "base_default": -0.0,
            "head_default": 0.0,
            "variants": {"reference": {}, "candidate": {"number": -0.0}},
        }
    ]
