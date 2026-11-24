from hashlib import sha256
from inspect import Parameter, Signature, signature

import pytest

from marshal_core.review_checks import compare_checks
from marshal_core.review_python_calls import PythonCallShape, python_call_evidence


def compare(base, head, *calls):
    return python_call_evidence(
        "patch", base, head, calls, base_revision="base", head_revision="head"
    )


def test_named_filter_detects_hidden_legacy_keyword_even_if_binding_still_works():
    def old(*, cache_key=None, **kwargs):
        raise AssertionError("body should remain untouched")

    def new(*, cache=None, **kwargs):
        raise AssertionError("body should remain untouched")

    kwargs = {"title": "Legacy cache keyword", "keywords": ("cache_key",)}
    evidence = compare(
        signature(old),
        signature(new),
        PythonCallShape(id="direct", **kwargs),
        PythonCallShape(id="filtered", filter_named_keywords=True, **kwargs),
    )

    assert evidence.patch_sha256 == sha256(b"patch").hexdigest()
    assert compare_checks(evidence.checks)["regressions"] == ["filtered"]
    direct, filtered = evidence.checks
    assert direct.base.status == direct.head.status == "pass"
    assert filtered.base.definition_sha256 == filtered.head.definition_sha256
    assert direct.head.definition_sha256 != filtered.head.definition_sha256
    assert 'filtering drops ["cache_key"]' in filtered.head.evidence


def test_preserves_exposed_alias_and_detects_tightened_positional_contract():
    head = Signature(
        [
            Parameter("request", Parameter.POSITIONAL_ONLY),
            Parameter("previous", Parameter.KEYWORD_ONLY, default=None),
        ]
    )
    base = Signature(
        [
            Parameter("request", Parameter.POSITIONAL_OR_KEYWORD),
            Parameter("previous", Parameter.KEYWORD_ONLY, default=None),
        ]
    )
    result = compare(
        base,
        head,
        PythonCallShape(
            id="legacy-call",
            title="Previous keyword",
            positional_count=1,
            keywords=("previous",),
            filter_named_keywords=True,
        ),
        PythonCallShape(id="named-request", title="Named request", keywords=("request",)),
    )

    assert compare_checks(result.checks)["regressions"] == ["named-request"]


def test_filter_only_checks_keyword_retention_for_a_forwarded_alias():
    base = Signature([Parameter("past", Parameter.POSITIONAL_OR_KEYWORD)])
    head = Signature(
        [
            Parameter("cache", Parameter.POSITIONAL_OR_KEYWORD),
            Parameter("past", Parameter.KEYWORD_ONLY, default=None),
        ]
    )
    result = compare(
        base,
        head,
        PythonCallShape(
            id="forwarded",
            title="Keep the old keyword",
            keywords=("past",),
            filter_named_keywords=True,
        ),
    )
    assert result.checks[0].base.status == result.checks[0].head.status == "pass"


def test_large_variadic_positional_counts_bind_without_allocating_values():
    def base(*args):
        pass

    def head(item):
        pass

    result = compare(
        signature(base),
        signature(head),
        PythonCallShape(
            id="variadic",
            title="Variadic inputs",
            positional_count=10**12,
        ),
    )
    assert compare_checks(result.checks)["regressions"] == ["variadic"]


def test_rejects_repeated_keyword_names_and_check_ids():
    with pytest.raises(ValueError, match="must be distinct"):
        PythonCallShape(id="a", title="Keyword input", keywords=("value", "value"))

    call = PythonCallShape(id="a", title="No input")
    with pytest.raises(ValueError, match="IDs must be distinct"):
        compare(Signature(), Signature(), call, call)


def test_keyword_witnesses_use_source_without_importing_defaults_or_decorators(tmp_path, capsys):
    import json

    from marshal_core.cli import main
    from marshal_core.review_python_calls import python_keyword_witnesses, python_source_signature

    base = """
class Route:
    @decorate()
    def call(self, request, /, context, *, prior=build_default(), tag):
        pass
"""
    head = base.replace("prior=build_default(), tag", "current=build_default(), tag, **options")
    older = python_source_signature(base, "Route.call")
    newer = python_source_signature(head, "Route.call")
    disappeared, introduced = python_keyword_witnesses(older, newer)
    assert disappeared["keyword"] == "prior"
    assert (disappeared["base_channel"], disappeared["head_channel"]) == ("named", "kwargs")
    assert disappeared["shape"].positional_count == 2
    assert disappeared["shape"].keywords == ("context", "tag", "prior")
    assert (introduced["base_channel"], introduced["head_channel"]) == ("rejected", "named")
    assert python_keyword_witnesses(older, older) == []
    first, second = tmp_path / "base.py", tmp_path / "head.py"
    first.write_text(base)
    second.write_text(head)
    assert main(["python-keyword-witnesses", str(first), str(second), "Route.call"]) == 0
    assert json.loads(capsys.readouterr().out) == [
        {**entry, "shape": entry["shape"].model_dump(mode="json")}
        for entry in (disappeared, introduced)
    ]


def test_keyword_witnesses_allow_positional_only_names_to_reach_kwargs():
    from marshal_core.review_python_calls import python_keyword_witnesses, python_source_signature

    def base(value=None):
        return value

    def head(value=None, /, **options):
        return options["value"]

    (witness,) = python_keyword_witnesses(signature(base), signature(head))
    shape = witness["shape"]
    assert witness["head_channel"] == "kwargs"
    assert head(**dict.fromkeys(shape.keywords, 7)) == 7
    assert (
        compare_checks(compare(signature(base), signature(head), shape).checks)["regressions"] == []
    )

    class Hidden:
        def method(self, __private=3):
            pass

    inferred = python_source_signature(
        "class Hidden:\n    def method(self, __private=3): pass", "Hidden.method"
    )
    assert inferred.parameters.keys() == signature(Hidden.method).parameters.keys()


def test_positional_witnesses_group_reordered_slots_when_same_call_still_binds(tmp_path, capsys):
    import json

    from marshal_core.cli import main
    from marshal_core.review_python_calls import (
        python_positional_witnesses,
        python_source_signature,
    )

    base = "def move(left, right, /, *, mode): return left, right, mode"
    head = "def move(right, left, /, *, mode): return left, right, mode"
    older, newer = [python_source_signature(s, "move") for s in (base, head)]
    (witness,) = python_positional_witnesses(older, newer)
    assert witness["base_binds"] and witness["head_binds"]
    assert witness["bindings"] == [
        {"position": 0, "base_parameter": "left", "head_parameter": "right"},
        {"position": 1, "base_parameter": "right", "head_parameter": "left"},
    ]
    assert witness["shape"].positional_count == 2
    assert witness["shape"].keywords == ("mode",)
    first, second = tmp_path / "base.py", tmp_path / "head.py"
    first.write_text(base)
    second.write_text(head)
    assert main(["python-positional-witnesses", str(first), str(second), "move"]) == 0
    assert json.loads(capsys.readouterr().out) == [
        {**witness, "shape": witness["shape"].model_dump(mode="json")}
    ]


def test_positional_witnesses_distinguish_keyword_only_variadic_and_rejected_slots():
    from marshal_core.review_python_calls import python_positional_witnesses

    def base(item, prefix=""):
        pass

    def keyword_only(item, *, prefix=""):
        pass

    def variadic(item, *args):
        pass

    (first,) = python_positional_witnesses(signature(base), signature(keyword_only))
    assert first["base_binds"] and not first["head_binds"]
    assert first["bindings"] == [
        {"position": 1, "base_parameter": "prefix", "head_parameter": None}
    ]
    (second,) = python_positional_witnesses(signature(variadic), signature(base))
    assert second["base_binds"] and second["head_binds"]
    assert second["bindings"] == [
        {"position": 1, "base_parameter": "*args", "head_parameter": "prefix"}
    ]
    assert python_positional_witnesses(signature(base), signature(base)) == []


def test_callsite_shapes_extract_literal_unpacking_and_report_unknown_sites(tmp_path, capsys):
    import json

    from marshal_core.cli import main
    from marshal_core.review_python_calls import python_callsite_shapes, python_source_signature

    source = """class Runner:
    def dispatch(self, target, extras, mapping):
        target.invoke(item, *(second, *[third]), good=True, **{"level": 1, "level": 2})
        target.invoke(*(extras,))
        target.invoke(*extras)
        target.invoke(**mapping)
        target.invoke(good=True, **{"good": False})
        other.invoke()
        def nested():
            target.invoke("not part of the selected scope")
"""
    extracted = python_callsite_shapes(
        source, "Runner.dispatch", "target.invoke", implicit_positional=1
    )
    assert [site["line"] for site in extracted["calls"]] == [3, 4]
    first, second = [site["shape"] for site in extracted["calls"]]
    assert first.positional_count == 4 and first.keywords == ("good", "level")
    assert second.positional_count == 2 and second.keywords == ()
    assert [entry["reason"] for entry in extracted["unresolved"]] == [
        "dynamic argument unpacking",
        "dynamic argument unpacking",
        "duplicate keyword after unpacking",
    ]
    sig = python_source_signature("def f(self, a, b, c, *, good, level): pass", "f")
    assert compare(sig, sig, first).checks[0].head.status == "pass"
    assert compare(sig, sig, second).checks[0].head.status == "fail"
    path = tmp_path / "caller.py"
    path.write_text(source)
    assert (
        main(
            [
                "python-callsite-shapes",
                str(path),
                "Runner.dispatch",
                "target.invoke",
                "--implicit-positional",
                "1",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        **extracted,
        "calls": [
            {**row, "shape": row["shape"].model_dump(mode="json")} for row in extracted["calls"]
        ],
    }


def test_callsite_shapes_resolve_only_recorded_unpacks_at_their_locations(tmp_path, capsys):
    import json

    from marshal_core.cli import main
    from marshal_core.review_python_calls import python_callsite_shapes

    source = """def dispatch(items, opts):
    target(*items, mode=True, **opts)
    target(**opts)
"""
    before = python_callsite_shapes(source, "dispatch", "target")
    first, second = before["unresolved"]
    assert [(info["kind"], info["expression"]) for info in first["unpacks"]] == [
        ("positional", "items"),
        ("keywords", "opts"),
    ]
    positional, keywords = (item["location"] for item in first["unpacks"])
    other = second["unpacks"][0]["location"]
    assert len({positional, keywords, other}) == 3
    partial = python_callsite_shapes(source, "dispatch", "target", unpack_bindings={positional: 0})
    assert partial["calls"] == []
    assert partial["unresolved"][0]["unpacks"] == [first["unpacks"][1]]
    full = {positional: 2, keywords: ["revision"], other: []}
    result = python_callsite_shapes(source, "dispatch", "target", unpack_bindings=full)
    assert result["unresolved"] == []
    one, two = [entry["shape"] for entry in result["calls"]]
    assert one.positional_count == 2 and one.keywords == ("mode", "revision")
    assert two.positional_count == 0 and two.keywords == ()
    duplicate = python_callsite_shapes(
        source, "dispatch", "target", unpack_bindings={**full, keywords: ["mode"]}
    )
    assert duplicate["unresolved"][0]["reason"] == "duplicate keyword after unpacking"
    with pytest.raises(ValueError, match="unused unpack binding locations"):
        python_callsite_shapes(source, "dispatch", "target", unpack_bindings={"99:99": []})
    with pytest.raises(ValueError, match="nonnegative integer"):
        python_callsite_shapes(source, "dispatch", "target", unpack_bindings={positional: True})
    with pytest.raises(ValueError, match="distinct string names"):
        python_callsite_shapes(source, "dispatch", "target", unpack_bindings={keywords: ["x", "x"]})

    path = tmp_path / "caller.py"
    path.write_text(source)
    manifest = tmp_path / "unpacks.json"
    manifest.write_text(json.dumps(full))
    assert (
        main(
            [
                "python-callsite-shapes",
                str(path),
                "dispatch",
                "target",
                "--unpack-bindings",
                str(manifest),
            ]
        )
        == 0
    )
    assert [row["shape"]["keywords"] for row in json.loads(capsys.readouterr().out)["calls"]] == [
        ["mode", "revision"],
        [],
    ]


def test_callsite_shapes_resolve_adjacent_dictionary_names_and_inner_expansions():
    from marshal_core.review_python_calls import python_callsite_shapes

    source = """def dispatch(item, extra):
    settings = {"required": item, **extra, "mode": "fixed"}
    if item:
        pass
    static = {"name": item}
    target(**static)
    options = {"base": item, **extra, "mode": "fixed"}
    target(item, **options)
    return target(**settings)
"""
    first = python_callsite_shapes(source, "dispatch", "target")
    (static,) = first["calls"]
    assert static["shape"].keywords == ("name",)
    inner, distant = first["unresolved"]
    assert inner["known_keywords"] == ["base", "mode"]
    assert distant["unpacks"][0]["expression"] == "settings"
    (slot,) = inner["unpacks"]
    assert slot["expression"] == "extra"
    captured = python_callsite_shapes(
        source, "dispatch", "target", unpack_bindings={slot["location"]: ["mode", "other"]}
    )
    assert len(captured["unresolved"]) == 1
    assert captured["calls"][1]["shape"].keywords == ("base", "mode", "other")


def test_callsite_shapes_leave_mutable_and_external_aliases_unresolved():
    from marshal_core.review_python_calls import python_callsite_shapes

    source = """def dispatch():
    global shared
    shared = {"in_source": True}
    target(**shared)
    changed = {"in_source": True}
    changed.update({"runtime": True})
    target(**changed)
    direct = {"in_source": True}
    target(mutate(direct), **direct)
"""
    result = python_callsite_shapes(source, "dispatch", "target")
    assert result["calls"] == []
    assert all("known_keywords" not in entry for entry in result["unresolved"])
    assert [entry["unpacks"][0]["expression"] for entry in result["unresolved"]] == [
        "shared",
        "changed",
        "direct",
    ]
