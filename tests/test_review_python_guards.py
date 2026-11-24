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
