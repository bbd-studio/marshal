import json

import pytest

from marshal_core.cli import main
from marshal_core.review_python_guards import python_guard_inputs


def test_guard_inputs_bind_truth_values_and_choose_nearest_changed_condition(tmp_path, capsys):
    base = """
class Router:
    def choose(self, opts, mode):
        if getattr(opts, "enabled", None):
            return "special"
        return "regular"
"""
    head = base.replace(
        'if getattr(opts, "enabled", None):',
        'if getattr(opts, "enabled", None) and mode == "direct":',
    )
    fields = {"on": 'getattr(opts, "enabled", None)', "mode": "mode"}
    domain = {"on": [False, True], "mode": ["direct", "other", "fallback"], "peer": [1, 2]}
    expected = [{"on": True, "mode": "other"}]
    assert python_guard_inputs(base, head, "Router.choose", fields, domain) == expected
    for name, value in (
        ("base", base),
        ("head", head),
        ("fields", json.dumps(fields)),
        ("domain", json.dumps(domain)),
    ):
        (tmp_path / name).write_text(value)
    assert (
        main(
            [
                "python-boundaries",
                str(tmp_path / "head"),
                "Router.choose",
                str(tmp_path / "fields"),
                "--guard-inputs",
                str(tmp_path / "base"),
                "--guard-domain",
                str(tmp_path / "domain"),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == expected


def test_guard_path_inputs_include_enclosing_then_and_else_conditions(tmp_path, capsys):
    from marshal_core.review_python_guards import python_guard_path_inputs

    base = '''
def select(name, suffix, mode):
    if mode:
        if suffix not in name:
            return "first"
    else:
        if suffix not in name:
            return "second"
'''
    head = base.replace("suffix not in name", 'not name.endswith(f".{suffix}")')
    fields = {"name": "name", "suffix": "suffix", "mode": "mode"}
    domain = {"mode": [False, True], "name": ["file.parquet", "parquet-source"], "suffix": ["parquet"]}
    expected = [
        {"mode": True, "name": "parquet-source", "suffix": "parquet"},
        {"mode": False, "name": "parquet-source", "suffix": "parquet"},
    ]
    assert python_guard_path_inputs(base, head, "select", fields, domain) == expected
    assert python_guard_inputs(base, head, "select", fields, domain) == [
        {"name": "parquet-source", "suffix": "parquet"},
    ]
    a, b, aliases, values = (tmp_path / name for name in ("base.py", "head.py", "fields.json", "domain.json"))
    for path, data in ((a, base), (b, head), (aliases, json.dumps(fields)), (values, json.dumps(domain))):
        path.write_text(data)
    argv = ["python-boundaries", str(b), "select", str(aliases),
            "--guard-path-inputs", str(a), "--input-domain", str(values)]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out) == expected


def test_guard_path_inputs_only_uses_declared_call_results_for_enclosing_conditions():
    from marshal_core.review_python_guards import python_guard_path_inputs

    base = '''
def rewrite(self, key):
    if key in ("old", "alternate"):
        if not tracing():
            notify()
        return "new"
    return key
'''
    head = base.replace('("old", "alternate")', '("old", "alternate") and key not in getattr(self, "fields", {})')
    fields = {"key": "key", "schema": 'getattr(self, "fields", {})', "tracing": "tracing()"}
    domain = {"key": ["new", "old"], "schema": [{}, {"old": True}], "tracing": [True, False]}
    assert python_guard_path_inputs(base, head, "rewrite", fields, domain) == [
        {"key": "old", "schema": {"old": True}},
        {"key": "old", "schema": {"old": True}, "tracing": False},
    ]


def test_changed_branch_inputs_reach_nested_code_and_else_edits(tmp_path, capsys):
    from marshal_core.review_python_guards import python_changed_branch_inputs, python_guard_path_inputs

    base = '''
def process(images):
    if images is not None:
        if len(images) > 0:
            return "old"
    else:
        return "missing"
    return "skip"
'''
    head = base.replace('"old"', '"new"').replace('"missing"', '"still missing"')
    fields = {"images": "images"}
    domain = {"images": [[], None, ["pixel"]]}
    expected = [{"images": ["pixel"]}, {"images": None}]
    assert python_guard_path_inputs(base, head, "process", fields, domain) == []
    assert python_changed_branch_inputs(base, head, "process", fields, domain) == expected
    a, b, bindings, data = (tmp_path / name for name in ("base.py", "head.py", "fields.json", "domain.json"))
    for file, content in ((a, base), (b, head), (bindings, json.dumps(fields)), (data, json.dumps(domain))):
        file.write_text(content)
    assert main(["python-boundaries", str(b), "process", str(bindings),
                 "--changed-branch-inputs", str(a), "--input-domain", str(data)]) == 0
    assert json.loads(capsys.readouterr().out) == expected


def test_changed_branch_inputs_omit_ambiguous_and_unbound_paths():
    from marshal_core.review_python_guards import python_changed_branch_inputs

    base = 'def run(x):\n    if x:\n        print("first")\n    if x:\n        return "old"\n'
    head = base.replace('"old"', '"new"')
    assert python_changed_branch_inputs(base, head, "run", {"x": "x"}, {"x": [False, True]}) == []
    base = base.replace("if x:\n        print", "if x and external():\n        print")
    head = base.replace('"first"', '"second"')
    assert python_changed_branch_inputs(base, head, "run", {"x": "x"}, {"x": [False, True]}) == []


def test_new_guard_pairs_hold_enclosing_context_and_skip_earlier_exits(tmp_path, capsys):
    from marshal_core.review_python_guards import python_new_guard_pairs

    base = """
def serve(blocked, active, option):
    if blocked:
        return "blocked"
    if active:
        return "open"
    return "idle"
"""
    head = base.replace('        return "open"', '        if option == "stop":\n            raise ValueError()\n        return "open"')
    fields = {name: name for name in ("blocked", "active", "option")}
    domain = {"blocked": [True, False], "active": [False, True], "option": ["ok", "stop"]}
    pair = [{
        "guard": "option == 'stop'",
        "reference": {"blocked": False, "active": True, "option": "ok"},
        "candidate": {"blocked": False, "active": True, "option": "stop"},
    }]
    assert python_new_guard_pairs(base, head, "serve", fields, domain) == pair
    assert python_new_guard_pairs(head, head, "serve", fields, domain) == []
    assert python_new_guard_pairs(base, head, "serve", fields, {**domain, "blocked": [True]}) == []
    original, revised, aliases, data = (tmp_path / name for name in ("base.py", "head.py", "fields.json", "domain.json"))
    for path, content in ((original, base), (revised, head),
                          (aliases, json.dumps(fields)), (data, json.dumps(domain))):
        path.write_text(content)
    assert main(["python-boundaries", str(revised), "serve", str(aliases),
                 "--new-guard-pairs", str(original), "--input-domain", str(data)]) == 0
    assert json.loads(capsys.readouterr().out) == pair


def test_assignment_inputs_find_numeric_changes_and_skip_invalid_rows():
    from marshal_core.review_python_guards import python_assignment_inputs

    base = """
def stage(prefix, cached, computed):
    count = (prefix + cached) // 4
    return count
"""
    head = base.replace("(prefix + cached)", "max(prefix + cached, computed)")
    fields = {name: name for name in ("prefix", "cached", "computed")}
    assert python_assignment_inputs(base, head, "stage", fields, {
        "prefix": [8, False], "cached": [4], "computed": [4, 20],
    }) == [{"prefix": 8, "cached": 4, "computed": 20}]
    before = "def count(n, unit):\n    total = max(1, n // unit)\n"
    after = before.replace("max(1, n // unit)", "n // unit")
    assert python_assignment_inputs(before, after, "count", {"n": "n", "unit": "unit"}, {
        "n": [3, 0], "unit": [0, 4],
    }) == [{"n": 3, "unit": 4}]


def test_assignment_inputs_support_conditional_extrema_and_ignore_shadowed_calls():
    from marshal_core.review_python_guards import python_assignment_inputs

    base = "def limit(n, labels, enabled):\n    count = min(n, labels)\n"
    head = base.replace("min(n, labels)", "min(n, labels) if enabled else n")
    fields = {name: name for name in ("n", "labels", "enabled")}
    domain = {"n": [2, 30], "labels": [26], "enabled": [True, False]}
    assert python_assignment_inputs(base, head, "limit", fields, domain) == [
        {"n": 30, "labels": 26, "enabled": False},
    ]
    assert python_assignment_inputs("from other import min\n" + base, head,
                                    "limit", fields, domain) == []


def test_call_argument_inputs_match_positional_and_reordered_keyword_arguments(tmp_path, capsys):
    from marshal_core.review_python_guards import python_call_argument_inputs

    base = """
def forward(size, capacity, active):
    emit("fixed", size)
    write(mode="replay", flag=active)
"""
    head = """
def forward(size, capacity, active):
    emit("fixed", max(size, capacity))
    write(flag=False, mode="replay")
"""
    domain = {"size": [2, 6], "capacity": [1, 4], "active": [False, True]}
    fields = {name: name for name in domain}
    expected = [{"size": 2, "capacity": 4}, {"active": True}]
    assert python_call_argument_inputs(base, head, "forward", fields, domain) == expected
    before, after, bindings, values = [tmp_path / name for name in (
        "base.py", "head.py", "fields.json", "domain.json",
    )]
    for path, data in ((before, base), (after, head), (bindings, json.dumps(fields)), (values, json.dumps(domain))):
        path.write_text(data)
    assert main(["python-boundaries", str(after), "forward", str(bindings),
                 "--call-argument-inputs", str(before), "--input-domain", str(values)]) == 0
    assert json.loads(capsys.readouterr().out) == expected


def test_call_argument_inputs_skip_ambiguous_calls_and_expanded_arguments():
    from marshal_core.review_python_guards import python_call_argument_inputs

    before = 'def send(n, extra):\n    call("same", n)\n    call("same", n)\n    send(n, **extra)\n'
    after = before.replace('call("same", n)', 'call("same", n + 1)', 1).replace(
        "send(n, **extra)", "send(n + 2, **extra)",
    )
    assert python_call_argument_inputs(before, after, "send", {"n": "n"}, {"n": [1, 2]}) == []


def test_call_argument_inputs_prioritize_multiple_observed_slot_changes():
    from marshal_core.review_python_guards import python_call_argument_inputs

    before = "def run(x, y):\n    send(x, y)\n"
    after = "def run(x, y):\n    send(max(x, 2), max(y, 3))\n"
    fields = {"x": "x", "y": "y"}
    domain = {"x": [4, 1], "y": [5, 2]}
    assert python_call_argument_inputs(before, after, "run", fields, domain) == [
        {"x": 1, "y": 2}, {"x": 4, "y": 2}, {"x": 1, "y": 5},
    ]
    assert python_call_argument_inputs(before, after, "run", fields, {"x": [4], "y": [5]}) == []


def test_call_argument_inputs_use_explicit_signature_for_position_to_keyword(tmp_path, capsys):
    before, after, fields, domain, signatures = [tmp_path / name for name in (
        "base.py", "head.py", "fields.json", "domain.json", "signatures.json",
    )]
    before.write_text("def run(label, count):\n    adapter.send(count, label)\n")
    after.write_text("def run(label, count):\n    adapter.send(count=count, label=label)\n")
    fields.write_text(json.dumps({"label": "label", "count": "count"}))
    domain.write_text(json.dumps({"label": ["a", "b"], "count": ["a", "b"]}))
    signatures.write_text(json.dumps({"adapter.send": ["label", "count"]}))
    args = ["python-boundaries", str(after), "run", str(fields),
            "--call-argument-inputs", str(before), "--input-domain", str(domain)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main([*args, "--call-signatures", str(signatures)]) == 0
    assert json.loads(capsys.readouterr().out) == [{"label": "a", "count": "b"}]


def test_call_argument_inputs_follow_local_values_into_the_outer_iterable():
    from marshal_core.review_python_guards import python_call_argument_inputs

    before = """
def run(shape, chunk):
    count = chunk
    stop = count * chunk
    return [item for item in fetch(stop)]
"""
    after = before.replace("count = chunk", "count = min(shape[0], chunk)")
    fields = {"shape": "shape", "chunk": "chunk"}
    domain = {"shape": [[3], [1], []], "chunk": [2]}
    assert python_call_argument_inputs(before, after, "run", fields, domain) == [
        {"shape": [1], "chunk": 2},
    ]
    assert python_call_argument_inputs(before, after, "run", {
        **fields, "captured": "count",
    }, {**domain, "captured": [1]}) == []
    inner_before, inner_after = (
        source.replace("[item for item in fetch(stop)]", "[fetch(item) for item in shape]")
        for source in (before, after)
    )
    assert python_call_argument_inputs(inner_before, inner_after, "run", fields, domain) == []


def test_call_argument_inputs_skip_unbound_branches_and_loop_writes():
    from marshal_core.review_python_guards import python_call_argument_inputs

    before = """
def run(x, switch):
    early = x
    for item in switch:
        early = x + 1
    if switch:
        branch = x
        branch_send(branch)
    send(early)
"""
    after = before.replace("early = x\n", "early = x + 2\n").replace("branch = x", "branch = x + 2")
    assert python_call_argument_inputs(before, after, "run", {"x": "x"}, {"x": [1, 2]}) == []


def test_call_argument_inputs_follow_nested_branch_writes_and_keep_prior_values():
    from marshal_core.review_python_guards import python_call_argument_inputs

    before = """
def run(active, special, size, width):
    count = size
    if active:
        count = count - 1
    send(count)
"""
    after = before.replace("        count = count - 1", """        if special:
            whole = (count - 1) // width
            count = whole * width
        else:
            count = count - 1""")
    domain = {"active": [False, True], "special": [False, True], "size": [8], "width": [4]}
    assert python_call_argument_inputs(before, after, "run", {name: name for name in domain}, domain) == [
        {"active": True, "special": True, "size": 8, "width": 4},
    ]


def test_call_argument_inputs_skip_branches_with_an_early_exit():
    from marshal_core.review_python_guards import python_call_argument_inputs

    before = """
def run(active, size):
    count = size
    if active:
        count = size - 1
        return count
    send(count)
"""
    after = before.replace("size - 1", "size - 2")
    assert python_call_argument_inputs(
        before, after, "run", {"active": "active", "size": "size"}, {"active": [True, False], "size": [8]},
    ) == []


def test_mapping_access_inputs_match_dynamic_keys_and_distinguish_null_from_absence():
    from marshal_core.review_python_guards import python_mapping_access_inputs

    before = "def read(data, key):\n    return data[key]\n"
    after = before.replace("data[key]", "data.get(key)")
    fields = {"entry": "data", "name": "key"}
    domain = {"entry": [{"present": None}, {"other": True}], "name": ["present", "other"]}
    expected = [{"entry": {"present": None}, "name": "other"}]
    assert python_mapping_access_inputs(before, after, "read", fields, domain) == expected
    assert python_mapping_access_inputs(after, before, "read", fields, domain) == expected
    assert python_mapping_access_inputs(before, after, "read", fields, {
        "entry": [{"present": None}, [1]], "name": ["present"],
    }) == []
    ambiguous = before.replace("    return", "    data[key]\n    return")
    assert python_mapping_access_inputs(ambiguous, after, "read", fields, domain) == []


def test_mapping_access_inputs_match_pop_with_default_and_ignore_stores(tmp_path, capsys):
    before, after, fields, values = [tmp_path / name for name in (
        "base.py", "head.py", "fields.json", "domain.json",
    )]
    before.write_text("def clean(config, save=False):\n    if save:\n        config['text'] = 'x'\n    return config.pop('text')\n")
    after.write_text(before.read_text().replace("pop('text')", "pop('text', None)"))
    fields.write_text(json.dumps({"payload": "config"}))
    values.write_text(json.dumps({"payload": [{"text": None}, {"other": True}]}))
    assert main(["python-boundaries", str(after), "clean", str(fields),
                 "--mapping-access-inputs", str(before), "--input-domain", str(values)]) == 0
    assert json.loads(capsys.readouterr().out) == [{"payload": {"other": True}}]


def test_new_guard_pairs_follow_filtered_reassignment_of_a_bound_parameter():
    from marshal_core.review_python_guards import python_new_guard_pairs

    before = "def first(rows):\n    return rows[0]\n"
    after = """def first(rows):
    rows = [item for item in rows if len(item["tokens"]) > 0]
    if not rows:
        raise ValueError("no tokens")
    return rows[0]
"""
    retained = [{"tokens": [1]}]
    removed = [{"tokens": []}]
    assert python_new_guard_pairs(before, after, "first", {"batch": "rows"}, {
        "batch": [retained, removed],
    }) == [{"guard": "not rows", "reference": {"batch": retained}, "candidate": {"batch": removed}}]


def test_guard_path_inputs_follow_a_changed_index_bound_from_a_local():
    from marshal_core.review_python_guards import python_guard_path_inputs

    before = """
def select(values, idx):
    allowed = idx <= len(values)
    if bool(allowed):
        return values[idx]
"""
    after = before.replace("<= len", "< len")
    fields = {"items": "values", "index": "idx"}
    values = {"items": [[3], [3, 4]], "index": [0, 1, 2]}
    assert python_guard_path_inputs(before, after, "select", fields, values) == [
        {"items": [3], "index": 1},
    ]
    assert python_guard_path_inputs(
        "from custom import bool\n" + before, "from custom import bool\n" + after, "select", fields, values,
    ) == []


def test_guard_path_inputs_skip_reconstructing_a_mutated_container():
    from marshal_core.review_python_guards import python_guard_path_inputs

    before = """
def select(extra):
    values = extra
    values.append(7)
    if values:
        return values[0]
"""
    after = before.replace("values = extra", "values = [1]")
    assert python_guard_path_inputs(before, after, "select", {"value": "extra"}, {"value": [[2], []]}) == []


def test_return_inputs_use_recorded_result_without_running_the_callee(tmp_path, capsys):
    original, updated, fields, values = [tmp_path / name for name in (
        "base.py", "head.py", "fields.json", "domain.json",
    )]
    original.write_text("def result(self, request):\n    return self.lookup(request)\n")
    updated.write_text(original.read_text().replace("lookup(request)", "lookup(request) or []"))
    fields.write_text(json.dumps({"observed": "self.lookup(request)"}))
    values.write_text(json.dumps({"observed": [[3], [4], None]}))
    assert main(["python-boundaries", str(updated), "result", str(fields),
                 "--return-inputs", str(original), "--input-domain", str(values)]) == 0
    assert json.loads(capsys.readouterr().out) == [{"observed": None}]


def test_return_inputs_bypass_earlier_exits_and_preserve_container_types():
    from marshal_core.review_python_guards import python_return_inputs

    original = """def split(text, stop):
    position = text.find(stop)
    if position != -1:
        return text, None
    return text, None
"""
    updated = original.rsplit("return text, None", 1)[0] + "return [text, None]\n"
    fields = {"value": "text", "end": "stop"}
    values = {"value": ["done!", "partial"], "end": ["!"]}
    assert python_return_inputs(original, updated, "split", fields, values) == [
        {"value": "partial", "end": "!"},
    ]
    assert python_return_inputs(
        original, updated, "split", {"value": "text"}, {"value": ["done!", "partial"]},
    ) == []


def test_guard_inputs_cover_both_directions_and_guard_against_ambiguous_bodies():
    base = 'def choose(mode, tag):\n    if tag is not None and mode == "legacy": return 1\n'
    head = 'def choose(mode, tag):\n    if tag is not None and mode == "new": return 1\n'
    fields = {"mode": "mode", "tag": "tag"}
    domain = {"mode": ["legacy", "new", "unknown"], "tag": [None, "a", "b"]}
    assert python_guard_inputs(base, head, "choose", fields, domain) == [
        {"mode": "legacy", "tag": "a"},
        {"mode": "new", "tag": "a"},
    ]
    assert (
        python_guard_inputs(base, head + "    if tag: return 1\n", "choose", fields, domain) == []
    )
    unsupported = head.replace('mode == "new"', "predicate(mode)")
    assert python_guard_inputs(base, unsupported, "choose", fields, domain) == []
    with pytest.raises(ValueError, match="exceeds max_combinations"):
        python_guard_inputs(base, head, "choose", fields, domain, max_combinations=4)


def test_assignment_inputs_trace_nested_conditionals_with_bound_enum_values(tmp_path, capsys):
    from marshal_core.review_python_guards import python_assignment_inputs

    base = """
def configure(model, mode):
    mode = Mode.READ if not model.active else Mode.WRITE if mode is None else mode
    return mode
"""
    head = base.replace(
        "Mode.READ if not model.active else Mode.WRITE if mode is None else mode",
        "(Mode.READ if not model.active else Mode.WRITE) if mode is None else mode",
    )
    fields = {
        "active": "model.active",
        "mode": "mode",
        "reader": "Mode.READ",
        "writer": "Mode.WRITE",
    }
    domain = {
        "active": [True, False],
        "mode": [None, "read", "write"],
        "reader": ["read"],
        "writer": ["write"],
        "peer": [3, 7],
    }
    expected = [{"active": False, "mode": "write", "reader": "read", "writer": "write"}]
    assert python_assignment_inputs(base, head, "configure", fields, domain) == expected
    assert python_guard_inputs(base, head, "configure", fields, domain) == []
    for name, value in (
        ("base", base),
        ("head", head),
        ("fields", json.dumps(fields)),
        ("domain", json.dumps(domain)),
    ):
        (tmp_path / name).write_text(value)
    assert (
        main(
            [
                "python-boundaries",
                str(tmp_path / "head"),
                "configure",
                str(tmp_path / "fields"),
                "--assignment-inputs",
                str(tmp_path / "base"),
                "--input-domain",
                str(tmp_path / "domain"),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == expected


def test_assignment_inputs_preserve_boolean_operand_values_and_skip_ambiguity():
    from marshal_core.review_python_guards import python_assignment_inputs

    base = 'def choose(mode):\n    output = mode or "legacy"\n    return output\n'
    head = base.replace('"legacy"', '"current"')
    fields, domain = {"mode": "mode"}, {"mode": ["explicit", "", None]}
    assert python_assignment_inputs(base, head, "choose", fields, domain) == [{"mode": ""}]
    ambiguous = head.replace("    return output", "    output = another()\n    return output")
    assert python_assignment_inputs(base, ambiguous, "choose", fields, domain) == []
    nested = head.replace(
        '    output = mode or "current"', '    if mode:\n        output = "current"'
    )
    assert python_assignment_inputs(base, nested, "choose", fields, domain) == []
