"""Compare declared Python call shapes against observed signatures."""

from collections.abc import Sequence
from hashlib import sha256
from inspect import Signature
import json
import sys

from pydantic import BaseModel, ConfigDict, Field, field_validator

from marshal_core.review_checks import CheckComparison, CheckEvidence, CheckObservation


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


def _bind(signature: Signature, call: PythonCallShape) -> tuple[bool, str]:
    # Excess positional values are interchangeable placeholders. Keeping one beyond the number
    # of parameters preserves overflow and variadic binding without allocating caller-sized lists.
    count = min(call.positional_count, len(signature.parameters) + 1)
    try:
        signature.bind(*([None] * count), **dict.fromkeys(call.keywords))
    except TypeError as error:
        return False, f"Call shape does not bind: {error}."
    return True, "Call shape binds."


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
