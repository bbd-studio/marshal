"""Trace changed eager imports to text anchors in pinned Python source."""

import ast
from collections import defaultdict, deque
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field

from marshal_core.review_api import RemovedImportCandidate, ReviewSourceExcerpt
from marshal_core.review_patch_locations import patch_file_paths, patch_locations


class ImportTraceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    anchors: list[str] = Field(min_length=1, max_length=8)
    dependency_revisions: dict[str, str] = Field(default_factory=dict)
    conditions: dict[str, bool] = Field(default_factory=dict)
    max_depth: int = Field(default=8, ge=1, le=16)
    max_files: int = Field(default=240, ge=1, le=1000)
    max_chains: int = Field(default=3, ge=1, le=12)


class ImportRemovalSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    dependency_revisions: dict[str, str] = Field(default_factory=dict)
    conditions: dict[str, bool] = Field(default_factory=dict)
    max_files: int = Field(default=240, ge=1, le=1000)
    max_candidates: int = Field(default=24, ge=1, le=100)
    include_exports: bool = False


@dataclass(frozen=True)
class _Module:
    repository: str
    revision: str
    path: str
    name: str
    package: bool


def _module(repository, revision, path):
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts[0] in {"src", "python"} and len(parts) > 1:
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


def _only_import_errors(node):
    if isinstance(node, ast.Tuple):
        return all(_only_import_errors(item) for item in node.elts)
    return isinstance(node, ast.Name) and node.id in {"ImportError", "ModuleNotFoundError"}


def _eager_imports(node, conditions, *, uncaught_attribute_error=False):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node
        return
    if uncaught_attribute_error and isinstance(node, (ast.Try, ast.TryStar)):
        if all(_only_import_errors(handler.type) for handler in node.handlers):
            for statement in node.body:
                yield from _eager_imports(statement, conditions, uncaught_attribute_error=True)
        return
    if isinstance(node, ast.If) and (outcome := _condition(node.test, conditions)) is not None:
        for statement in (node.body if outcome else node.orelse):
            yield from _eager_imports(statement, conditions, uncaught_attribute_error=uncaught_attribute_error)
        return
    if uncaught_attribute_error and isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
        return
    for child in ast.iter_child_nodes(node):
        yield from _eager_imports(child, conditions, uncaught_attribute_error=uncaught_attribute_error)


def _imports(node, owner, *, include_members=True):
    if isinstance(node, ast.Import):
        return [item.name for item in node.names]
    module = node.module or ""
    if node.level:
        package = owner.name.split(".") if owner.package else owner.name.split(".")[:-1]
        if node.level > len(package):
            return []
        prefix = package[:len(package) - node.level + 1]
        module = ".".join([*prefix, *([module] if module else [])])
    members = [f"{module}.{item.name}" for item in node.names if item.name != "*"] if include_members else []
    return [module, *members]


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


def discover_import_context(
    patch, repository, revision, dependencies, spec, *, tracked, read, search,
    select_sink=None, on_route=None, is_entry=None, uncaught_attribute_error=False,
):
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
            edges[item] = [(target, node)
                           for node in _eager_imports(tree, spec.conditions, uncaught_attribute_error=uncaught_attribute_error)
                           for target in _targets(node, item, modules)]
        return edges[item]

    entries = defaultdict(list)
    for path, changed in patch_locations(patch).items():
        owner = by_path.get((repository, revision, path))
        if owner is not None:
            for target, node in imports_from(owner):
                if (any(changed.get(line) == "changed_line" for line in range(node.lineno, node.end_lineno + 1))
                        and (is_entry is None or is_entry(owner, node))):
                    entries[target].append((owner, node.lineno))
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
            line = (select_sink(target, lines) if select_sink is not None else next(
                (i for i, value in enumerate(lines, 1) if any(anchor in value for anchor in spec.anchors)), None,
            ))
            if line is None:
                continue
            queue = deque([(target, [(target, line)])])
            queued = defaultdict(int)
            while queue:
                node, chain = queue.popleft()
                for owner, start in entries.get(node, ()):
                    for member, location in [(owner, start), *chain]:
                        add(member, location, owner.path)
                    if on_route is not None:
                        on_route(owner, start, chain)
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
                        for callee, imported in imports_from(caller):
                            if callee == node:
                                queue.append((caller, [(caller, imported.lineno), *chain]))
                                queued[caller] += 1
                                break
    return list(output.values())


def _required_imports(body, conditions):
    for statement in body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            yield statement
        elif isinstance(statement, ast.ClassDef):
            yield from _required_imports(statement.body, conditions)
        elif isinstance(statement, ast.If):
            outcome = _condition(statement.test, conditions)
            if outcome is not None:
                yield from _required_imports(statement.body if outcome else statement.orelse, conditions)


def discover_removed_imports(
    patch, repository, base, head, dependencies, spec, *, tracked, read, search, history=None,
):
    """Find required imports broken by a deletion or reintroduced after a prior removal."""
    snapshots = [(repository, head), *dependencies.items()]
    available = set()
    callers = {}
    for repo, revision in snapshots:
        for path in tracked(repo, revision):
            if path.endswith(".py") and (module := _module(repo, revision, path)) is not None:
                parts = module.name.split(".")
                available.update(".".join(parts[:end]) for end in range(1, len(parts) + 1))
                callers[repo, revision, path] = module

    changed = patch_file_paths(patch)
    previous = defaultdict(list)
    for path in tracked(repository, base):
        if path.endswith(".py") and (module := _module(repository, base, path)) is not None:
            previous[module.name].append(module)
    removed = [
        modules[0] for name, modules in previous.items()
        if len(modules) == 1 and name not in available and modules[0].path in changed
    ]
    candidates, excerpts = [], {}
    cache = {}

    def imports_of(caller):
        if caller not in cache:
            if len(cache) >= spec.max_files:
                return [], []
            text = read(caller.repository, caller.revision, caller.path)
            try:
                body = ast.parse(text).body
            except SyntaxError:
                body = []
            cache[caller] = (text.splitlines(keepends=True), [
                (name, node.lineno, node.end_lineno) for node in _required_imports(body, spec.conditions)
                for name in _imports(node, caller, include_members=False)
            ])
        return cache[caller]

    def add_source(item, lines, line, anchor, role):
        start = max(0, line - 4)
        text = "".join(lines[start:line + 8])
        if text:
            excerpts[item, start, anchor] = ReviewSourceExcerpt(
                repository=item.repository, revision=item.revision, role=role,
                path=item.path, start_line=start + 1, text=text,
                sha256=sha256(text.encode()).hexdigest(), paths=[anchor],
            )

    def record(caller, lines, line, absent, anchor, role):
        candidates.append(RemovedImportCandidate(
            module=absent.name, removed_path=absent.path, former_revision=absent.revision, anchor_path=anchor,
            caller_repository=caller.repository, caller_revision=caller.revision, caller_path=caller.path, line=line,
        ))
        add_source(caller, lines, line, anchor, role)
        if (absent, 0, anchor) not in excerpts:
            old_lines = read(repository, absent.revision, absent.path).splitlines(keepends=True)
            add_source(absent, old_lines, 1, anchor, "base" if absent.revision == base else "history")

    for absent in removed:
        for repo, revision in snapshots:
            for path in search(repo, revision, _terms(absent)):
                caller = callers.get((repo, revision, path))
                if caller is None:
                    continue
                lines, imports = imports_of(caller)
                for name, line, _ in dict.fromkeys(imports):
                    if name != absent.name:
                        continue
                    record(caller, lines, line, absent, absent.path, "head" if repo == repository else "dependency")
                    if len(candidates) >= spec.max_candidates:
                        return candidates, list(excerpts.values())
    if history is None:
        return candidates, list(excerpts.values())

    roots = {module.name.split(".")[0] for module in callers.values() if module.repository == repository}
    history_cache = {}
    for path, changed_lines in patch_locations(patch).items():
        if (caller := callers.get((repository, head, path))) is None:
            continue
        lines, imports = imports_of(caller)
        for name, first, last in dict.fromkeys(imports):
            if (not name or name in available or name in previous or name.split(".")[0] not in roots
                    or not any(changed_lines.get(i) == "changed_line" for i in range(first, last + 1))):
                continue
            if name not in history_cache:
                if len(history_cache) >= spec.max_files:
                    continue
                history_cache[name] = history(name)
            if (former := history_cache[name]) is not None:
                old_revision, old_path = former
                absent = _module(repository, old_revision, old_path)
                if absent is not None and absent.name == name:
                    record(caller, lines, first, absent, path, "head")
                    if len(candidates) >= spec.max_candidates:
                        return candidates, list(excerpts.values())
    return candidates, list(excerpts.values())
