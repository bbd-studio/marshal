"""Resolve authored Python test definitions for JUnit observations."""

import ast
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Literal

from marshal_core.review_api import ReviewEvidenceBundle, ReviewSourceExcerpt
from marshal_core.review_evidence import _git


def find_test_definition(source: str, classes: list[str], name: str) -> tuple[int, int] | None:
    try:
        body = ast.parse(source).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    for classname in classes:
        matches = [node for node in body if isinstance(node, ast.ClassDef) and node.name == classname]
        if len(matches) != 1:
            return None
        body = matches[0].body
    matches = [
        node for node in body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]
    if len(matches) != 1 or matches[0].end_lineno is None:
        return None
    node = matches[0]
    start = min(node.lineno, *(part.lineno for part in node.decorator_list)) if node.decorator_list else node.lineno
    return start, node.end_lineno


def attach_junit_test_sources(
    bundle: ReviewEvidenceBundle, checkout: Path, side: Literal["base", "head"],
) -> ReviewEvidenceBundle:
    """Use the exact tracked test definitions for the chosen test revision."""
    revisions = (bundle.base_revision, bundle.head_revision)
    for revision in revisions:
        resolved = _git(checkout, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").strip()
        if resolved != revision:
            raise ValueError("JUnit test source requires the resolved base and head Git commit IDs")
    patch = _git(checkout, "diff", "--no-ext-diff", "--no-textconv", "--no-color", *revisions, "--")
    if sha256(patch.encode()).hexdigest() != bundle.patch_sha256:
        raise ValueError("JUnit evidence does not match the Git revision pair")
    revision = bundle.base_revision if side == "base" else bundle.head_revision
    modules = defaultdict(list)
    for file in _git(checkout, "ls-tree", "-r", "--name-only", "-z", revision).split("\0"):
        path = PurePosixPath(file)
        if path.suffix == ".py":
            modules[path.stem].append(path)

    @lru_cache(maxsize=16)
    def source(path: PurePosixPath) -> str:
        ref = f"{revision}:{path.as_posix()}"
        if int(_git(checkout, "cat-file", "-s", ref)) > 1_048_576:
            return ""
        try:
            return _git(checkout, "show", ref)
        except UnicodeDecodeError:
            return ""

    @lru_cache(maxsize=64)
    def find_definition(classname: str, name: str):
        components = classname.split(".")
        matches = []
        for split in range(len(components), 0, -1):
            module, classes = components[:split], components[split:]
            qualified = tuple([*module[:-1], f"{module[-1]}.py"])
            candidates = [path for path in modules[module[-1]] if path.parts[-len(qualified):] == qualified]
            matches.extend(
                (path, span) for path in candidates
                if (span := find_test_definition(source(path), classes, name)) is not None
            )
        return matches[0] if len(matches) == 1 else None

    sources = list(bundle.sources)
    seen = {(item.path, item.start_line) for item in sources if item.role == side}
    for observation in bundle.observations:
        identity = observation.input
        if not isinstance(identity, dict):
            continue
        classname, name = identity.get("classname"), identity.get("test")
        if not isinstance(classname, str) or not isinstance(name, str):
            continue
        if (match := find_definition(classname, name.partition("[")[0])) is None:
            continue
        path, (start, end) = match
        label = path.as_posix()
        if (label, start) in seen or end - start >= 80:
            continue
        text = "".join(source(path).splitlines(keepends=True)[start - 1:end])
        if len(text) > 3_500:
            continue
        sources.append(ReviewSourceExcerpt(
            repository=bundle.repository, revision=revision, role=side, path=label,
            start_line=start, text=text, sha256=sha256(text.encode()).hexdigest(),
        ))
        seen.add((label, start))
        if len(sources) - len(bundle.sources) >= 8:
            break
    return ReviewEvidenceBundle.model_validate({**bundle.model_dump(), "sources": sources})
