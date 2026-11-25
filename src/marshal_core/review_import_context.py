"""Trace changed eager imports to text anchors in pinned Python source."""

import ast
from collections import defaultdict, deque
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

from marshal_core.review_api import ReviewSourceExcerpt
from marshal_core.review_patch_locations import patch_locations


class ImportTraceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    anchors: list[str] = Field(min_length=1, max_length=8)
    dependency_revisions: dict[str, str] = Field(default_factory=dict)
    conditions: dict[str, bool] = Field(default_factory=dict)
    max_depth: int = Field(default=8, ge=1, le=16)
    max_files: int = Field(default=240, ge=1, le=1000)
    max_chains: int = Field(default=3, ge=1, le=12)


@dataclass(frozen=True)
class _Module:
    repository: str
    revision: str
    path: str
    name: str
    package: bool


def _module(repository, revision, path):
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    package = parts[-1] == "__init__"
    if package:
        parts = parts[:-1]
    if parts and all(part.isidentifier() for part in parts):
        return _Module(repository, revision, path, ".".join(parts), package)
    return None


def _condition(node, known):
    expression = ast.unparse(node)
    if expression in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}:
        return False
    if expression in known:
        return known[expression]
    if isinstance(node, ast.Constant) and type(node.value) is bool:
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = _condition(node.operand, known)
        return None if value is None else not value
    if isinstance(node, ast.BoolOp):
        values = [_condition(child, known) for child in node.values]
        decisive = isinstance(node.op, ast.Or)
        if decisive in values:
            return decisive
        if None not in values:
            return not decisive
    return None


def _eager_imports(node, conditions):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node
        return
    if isinstance(node, ast.If) and (outcome := _condition(node.test, conditions)) is not None:
        for statement in (node.body if outcome else node.orelse):
            yield from _eager_imports(statement, conditions)
        return
    for child in ast.iter_child_nodes(node):
        yield from _eager_imports(child, conditions)


def _imports(node, owner):
    if isinstance(node, ast.Import):
        return [item.name for item in node.names]
    module = node.module or ""
    if node.level:
        package = owner.name.split(".") if owner.package else owner.name.split(".")[:-1]
        if node.level > len(package):
            return []
        prefix = package[:len(package) - node.level + 1]
        module = ".".join([*prefix, *([module] if module else [])])
    return [module, *(f"{module}.{item.name}" for item in node.names if item.name != "*")]


def _targets(node, owner, modules):
    for name in _imports(node, owner):
        parts = name.split(".")
        for depth in range(1, len(parts) + 1):
            if (target := modules.get(".".join(parts[:depth]))) is not None and target != owner:
                yield target


def _terms(module):
    parts = module.name.split(".")
    relative = ".".join(parts[-2:])
    leaf = parts[-1]
    return list(dict.fromkeys((module.name, f".{relative}", f"from .{leaf} import", f"import {leaf}")))


def discover_import_context(patch, repository, revision, dependencies, spec, *, tracked, read, search):
    """Collect source on bounded import routes, with repository and revision provenance."""
    if any(not anchor.strip() or "\n" in anchor or "\x00" in anchor for anchor in spec.anchors):
        raise ValueError("import trace anchors must be nonempty single-line text")
    snapshots = [(repository, revision), *dependencies.items()]
    by_path = {}
    by_name = defaultdict(list)
    for repo, commit in snapshots:
        for path in tracked(repo, commit):
            if path.endswith(".py") and (item := _module(repo, commit, path)) is not None:
                by_path[repo, commit, path] = item
                by_name[item.name].append(item)
    modules = {name: matches[0] for name, matches in by_name.items() if len(matches) == 1}
    texts = {}
    edges = {}

    def text_for(item):
        if item not in texts:
            if len(texts) >= spec.max_files:
                return None
            texts[item] = read(item.repository, item.revision, item.path).splitlines(keepends=True)
        return texts[item]

    def imports_from(item):
        if item not in edges:
            lines = text_for(item)
            try:
                tree = ast.parse("".join(lines)) if lines else ast.Module(body=[])
            except SyntaxError:
                tree = ast.Module(body=[])
            edges[item] = [(target, node.lineno, node.end_lineno)
                           for node in _eager_imports(tree, spec.conditions) for target in _targets(node, item, modules)]
        return edges[item]

    entries = defaultdict(list)
    for path, changed in patch_locations(patch).items():
        owner = by_path.get((repository, revision, path))
        if owner is not None:
            for target, first, last in imports_from(owner):
                if any(changed.get(line) == "changed_line" for line in range(first, last + 1)):
                    entries[target].append((owner, first))
    if not entries:
        return []

    output = {}
    routes = 0

    def add(item, line, anchor):
        lines = text_for(item)
        if lines is None:
            return
        start = max(0, line - 5)
        text = "".join(lines[start:line + 12])
        key = item, start, anchor
        if text and key not in output:
            output[key] = ReviewSourceExcerpt(
                repository=item.repository, revision=item.revision,
                role="head" if item.repository == repository else "dependency",
                path=item.path, start_line=start + 1, text=text,
                sha256=sha256(text.encode()).hexdigest(), paths=[anchor],
            )

    for repo, commit in snapshots:
        for path in search(repo, commit, spec.anchors):
            target = by_path.get((repo, commit, path))
            lines = text_for(target) if target is not None else None
            if lines is None:
                continue
            line = next((i for i, value in enumerate(lines, 1)
                         if any(anchor in value for anchor in spec.anchors)), None)
            if line is None:
                continue
            queue = deque([(target, [(target, line)])])
            queued = defaultdict(int)
            while queue:
                node, chain = queue.popleft()
                for owner, start in entries.get(node, ()):
                    for member, location in [(owner, start), *chain]:
                        add(member, location, owner.path)
                    routes += 1
                    if routes >= spec.max_chains:
                        return list(output.values())
                if len(chain) >= spec.max_depth or len(texts) >= spec.max_files:
                    continue
                for caller_repo, caller_revision in snapshots:
                    for caller_path in search(caller_repo, caller_revision, _terms(node)):
                        caller = by_path.get((caller_repo, caller_revision, caller_path))
                        if (caller is None or queued[caller] >= spec.max_chains
                                or any(member == caller for member, _ in chain)):
                            continue
                        for callee, start, _ in imports_from(caller):
                            if callee == node:
                                queue.append((caller, [(caller, start), *chain]))
                                queued[caller] += 1
                                break
    return list(output.values())
