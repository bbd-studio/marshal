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
