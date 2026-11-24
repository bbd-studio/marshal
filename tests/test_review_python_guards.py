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
