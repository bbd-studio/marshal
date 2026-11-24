"""Compare declared Python call shapes against observed signatures."""

import ast
from collections.abc import Mapping, Sequence
from hashlib import sha256
from inspect import Parameter, Signature
import json
import sys
from typing import Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, field_validator

from marshal_core.review_checks import CheckComparison, CheckEvidence, CheckObservation
from marshal_core.review_python_boundaries import (
    _find_function,
    _nodes,
    _parameter_defaults,
    _parse,
)


class PythonCallShape(BaseModel):
    """A positional count and the keyword names a caller expects to pass."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    positional_count: int = Field(default=0, ge=0)
    keywords: tuple[str, ...] = ()
    filter_named_keywords: bool = False

    @field_validator("keywords")
    @classmethod
    def distinct_keywords(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        # Empty strings are legal keys in **kwargs, as are names with whitespace.
        if len(set(names)) != len(names):
            raise ValueError("call shape keyword names must be distinct")
        return names


KeywordChannel = Literal["named", "kwargs", "rejected"]
_KEYWORD_KINDS = {Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY}
_POSITIONAL_KINDS = {Parameter.POSITIONAL_ONLY, Parameter.POSITIONAL_OR_KEYWORD}


class PythonKeywordWitness(TypedDict):
    keyword: str
    base_channel: KeywordChannel
    head_channel: KeywordChannel
    shape: PythonCallShape


class PositionalBinding(TypedDict):
    position: int
    base_parameter: str | None
    head_parameter: str | None


class PythonPositionalWitness(TypedDict):
    bindings: list[PositionalBinding]
    base_binds: bool
    head_binds: bool
    shape: PythonCallShape


class PythonCallSite(TypedDict):
    line: int
    column: int
    shape: PythonCallShape


class UnresolvedUnpack(TypedDict):
    location: str
    kind: Literal["positional", "keywords"]
    expression: str


class UnresolvedPythonCallSite(TypedDict):
    line: int
    column: int
    reason: str
    unpacks: NotRequired[list[UnresolvedUnpack]]


class PythonCallSiteShapes(TypedDict):
    calls: list[PythonCallSite]
    unresolved: list[UnresolvedPythonCallSite]


def python_source_signature(source: str, function: str) -> Signature:
    """Read a function's binding shape. Substitute None for each declared default."""
    args = _find_function(_parse(source), function).args
    owner = function.rsplit(".", 2)[-2].lstrip("_") if "." in function else ""

    def parameter_name(name):
        if owner and name.startswith("__") and not name.endswith("__"):
            return f"_{owner}{name}"
        return name

    optional = {arg.arg for arg, value in _parameter_defaults(args) if value is not None}
    groups = (
        (Parameter.POSITIONAL_ONLY, args.posonlyargs),
        (Parameter.POSITIONAL_OR_KEYWORD, args.args),
        (Parameter.VAR_POSITIONAL, [args.vararg] if args.vararg else []),
        (Parameter.KEYWORD_ONLY, args.kwonlyargs),
        (Parameter.VAR_KEYWORD, [args.kwarg] if args.kwarg else []),
    )
    return Signature(
        Parameter(
            parameter_name(arg.arg),
            kind,
            default=None if arg.arg in optional else Parameter.empty,
        )
        for kind, arguments in groups
        for arg in arguments
    )


def _unpack_binding(argument, kind, bindings, unresolved):
    location = f"{argument.lineno}:{argument.col_offset}"
    if location not in bindings:
        unresolved.append(
            {
                "location": location,
                "kind": kind,
                "expression": ast.unparse(argument.value),
            }
        )
        return None
    value = bindings.pop(location)
    if kind == "positional":
        if type(value) is not int or value < 0:
            raise ValueError(
                f"positional unpack binding at {location} must be a nonnegative integer"
            )
    elif (
        not isinstance(value, list)
        or any(not isinstance(name, str) for name in value)
        or len(value) != len(set(value))
    ):
        raise ValueError(f"keyword unpack binding at {location} must list distinct string names")
    return value


def _positional_argument_count(arguments, bindings, unresolved):
    count = 0
    for argument in arguments:
        if not isinstance(argument, ast.Starred):
            count += 1
            continue
        if isinstance(argument.value, (ast.Tuple, ast.List)):
            count += _positional_argument_count(argument.value.elts, bindings, unresolved)
        else:
            count += _unpack_binding(argument, "positional", bindings, unresolved) or 0
    return count


def _keyword_argument_names(arguments, bindings, unresolved):
    names = []
    for argument in arguments:
        if argument.arg is not None:
            names.append(argument.arg)
        elif isinstance(argument.value, ast.Dict) and all(
            isinstance(key, ast.Constant) and isinstance(key.value, str)
            for key in argument.value.keys
        ):
            names.extend(dict.fromkeys(key.value for key in argument.value.keys))
        else:
            names.extend(_unpack_binding(argument, "keywords", bindings, unresolved) or ())
    return tuple(names)


def python_callsite_shapes(
    source: str,
    caller: str,
    callee: str,
    *,
    implicit_positional: int = 0,
    unpack_bindings: Mapping[str, int | list[str]] | None = None,
) -> PythonCallSiteShapes:
    """Collect direct call shapes without executing the supplied caller."""
    if not all(part.isidentifier() for part in callee.split(".")):
        raise ValueError("callee must be a Python identifier or dotted attribute")
    callee = ast.unparse(_parse(callee, expression=True).body)
    if type(implicit_positional) is not int or implicit_positional < 0:
        raise ValueError("implicit_positional must be a nonnegative integer")
    if unpack_bindings is not None and (
        not isinstance(unpack_bindings, Mapping)
        or any(not isinstance(location, str) for location in unpack_bindings)
    ):
        raise ValueError("unpack_bindings must map source locations to recorded unpack shapes")
    bindings = dict(unpack_bindings or {})
    target = _find_function(_parse(source), caller)
    calls = []
    unresolved = []
    for node in _nodes(target.body):
        if not isinstance(node, ast.Call) or ast.unparse(node.func) != callee:
            continue
        location = {"line": node.lineno, "column": node.col_offset}
        missing = []
        count = _positional_argument_count(node.args, bindings, missing)
        names = _keyword_argument_names(node.keywords, bindings, missing)
        if missing:
            unresolved.append(
                {**location, "reason": "dynamic argument unpacking", "unpacks": missing}
            )
        elif len(names) != len(set(names)):
            unresolved.append({**location, "reason": "duplicate keyword after unpacking"})
        else:
            shape = PythonCallShape(
                id=f"call:{node.lineno}:{node.col_offset}",
                title=f"{callee} call at line {node.lineno}",
                positional_count=count + implicit_positional,
                keywords=names,
            )
            calls.append({**location, "shape": shape})
    if bindings:
        raise ValueError(f"unused unpack binding locations: {', '.join(sorted(bindings))}")
    return {"calls": calls, "unresolved": unresolved}


def _bind(signature: Signature, call: PythonCallShape) -> tuple[bool, str]:
    # Excess positional values are interchangeable placeholders. Keeping one beyond the number
    # of parameters preserves overflow and variadic binding without allocating caller-sized lists.
    count = min(call.positional_count, len(signature.parameters) + 1)
    keywords = dict.fromkeys(call.keywords)
    if any(parameter.kind == Parameter.VAR_KEYWORD for parameter in signature.parameters.values()):
        # Python accepts a positional-only parameter name in **kwargs. Signature.bind
        # can reject that name if the positional argument is omitted.
        for parameter in signature.parameters.values():
            if parameter.kind == Parameter.POSITIONAL_ONLY:
                keywords.pop(parameter.name, None)
    try:
        signature.bind(*([None] * count), **keywords)
    except TypeError as error:
        return False, f"Call shape does not bind: {error}."
    return True, "Call shape binds."


def _keyword_channel(signature: Signature, call: PythonCallShape, name: str) -> KeywordChannel:
    if not _bind(signature, call)[0]:
        return "rejected"
    parameter = signature.parameters.get(name)
    return "named" if parameter is not None and parameter.kind in _KEYWORD_KINDS else "kwargs"


def python_keyword_witnesses(base: Signature, head: Signature) -> list[PythonKeywordWitness]:
    """Propose minimal calls for keywords declared by exactly one of two signatures."""
    witnesses = []
    named = [
        [p.name for p in signature.parameters.values() if p.kind in _KEYWORD_KINDS]
        for signature in (base, head)
    ]
    for origin, names, other in ((base, named[0], named[1]), (head, named[1], named[0])):
        required = [p for p in origin.parameters.values() if p.default is Parameter.empty]
        positional_count = sum(p.kind == Parameter.POSITIONAL_ONLY for p in required)
        keywords = tuple(p.name for p in required if p.kind in _KEYWORD_KINDS)
        for name in names:
            if name in other:
                continue
            call = PythonCallShape(
                id=f"keyword:{name}",
                title=f"Call with explicit {name} keyword",
                positional_count=positional_count,
                keywords=keywords if name in keywords else (*keywords, name),
            )
            witnesses.append(
                {
                    "keyword": name,
                    "base_channel": _keyword_channel(base, call, name),
                    "head_channel": _keyword_channel(head, call, name),
                    "shape": call,
                }
            )
    return witnesses


def _positional_slots(signature: Signature):
    names = []
    tail = None
    for parameter in signature.parameters.values():
        if parameter.kind in _POSITIONAL_KINDS:
            names.append(parameter.name)
        elif parameter.kind == Parameter.VAR_POSITIONAL:
            tail = f"*{parameter.name}"
    return names, tail


def python_positional_witnesses(base: Signature, head: Signature) -> list[PythonPositionalWitness]:
    """Propose calls that exercise changed positional bindings, even when both bind."""
    (before, base_tail), (after, head_tail) = map(_positional_slots, (base, head))
    witnesses: dict[tuple[int, tuple[str, ...]], PythonPositionalWitness] = {}
    for position in range(max(len(before), len(after))):
        a = before[position] if position < len(before) else base_tail
        b = after[position] if position < len(after) else head_tail
        if a == b:
            continue
        origin = base if a is not None else head
        required = [p for p in origin.parameters.values() if p.default is Parameter.empty]
        count = max(position + 1, sum(p.kind in _POSITIONAL_KINDS for p in required))
        keywords = tuple(p.name for p in required if p.kind == Parameter.KEYWORD_ONLY)
        key = count, keywords
        if key not in witnesses:
            call = PythonCallShape(
                id=f"positional:{position}",
                title=f"Call with {count} positional arguments",
                positional_count=count,
                keywords=keywords,
            )
            witnesses[key] = {
                "bindings": [],
                "base_binds": _bind(base, call)[0],
                "head_binds": _bind(head, call)[0],
                "shape": call,
            }
        witnesses[key]["bindings"].append(
            {"position": position, "base_parameter": a, "head_parameter": b}
        )
    return list(witnesses.values())


def _observe(
    signature: Signature,
    call: PythonCallShape,
    revision: str,
    definition: str,
) -> CheckObservation:
    keywords = json.dumps(call.keywords, ensure_ascii=False)
    if call.filter_named_keywords:
        dropped = [name for name in call.keywords if name not in signature.parameters]
        accepts = not dropped
        result = (
            f"Named-parameter filtering drops {json.dumps(dropped, ensure_ascii=False)}."
            if dropped
            else "Named-parameter filtering retains every keyword."
        )
        evidence = f"Keywords {keywords}. {result}"
    else:
        accepts, result = _bind(signature, call)
        evidence = f"{call.positional_count} positional, keywords {keywords}. {result}"
    return CheckObservation(
        revision=revision,
        definition_sha256=definition,
        status="pass" if accepts else "fail",
        evidence=evidence,
    )


def python_call_evidence(
    diff: str,
    base: Signature,
    head: Signature,
    calls: Sequence[PythonCallShape],
    *,
    base_revision: str,
    head_revision: str,
) -> CheckEvidence:
    """Check binding or keyword retention for identical inputs on two signatures."""
    if len({call.id.strip() for call in calls}) != len(calls):
        raise ValueError("call shape IDs must be distinct")
    comparisons = []
    for call in calls:
        definition = sha256(
            json.dumps(
                {
                    "check": "python-call-shape-v1",
                    "python": [sys.implementation.name, *sys.version_info],
                    "positional_count": 0 if call.filter_named_keywords else call.positional_count,
                    "keywords": call.keywords,
                    "filter_named_keywords": call.filter_named_keywords,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        comparisons.append(
            CheckComparison(
                id=call.id,
                title=call.title,
                base=_observe(base, call, base_revision, definition),
                head=_observe(head, call, head_revision, definition),
            )
        )
    return CheckEvidence(patch_sha256=sha256(diff.encode()).hexdigest(), checks=comparisons)
