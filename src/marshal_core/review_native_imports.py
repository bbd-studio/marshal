"""Discover eager native operator reads absent from a selected build registry."""

import ast
from hashlib import sha256
import json
import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

from marshal_core.review_api import NativeImportCandidate, ReviewSourceExcerpt, _validate_paths
from marshal_core.review_import_context import (
    ImportTraceSpec, _condition, _eager_imports, _imports, discover_import_context,
)
from marshal_core.review_launch_context import _GO_TOKEN

_SYMBOL = re.compile(r"([A-Za-z_]\w*)\(")
_REGISTRATION_BLOCKS = {
    "TORCH_LIBRARY", "TORCH_LIBRARY_FRAGMENT", "TORCH_LIBRARY_EXPAND", "TORCH_LIBRARY_FRAGMENT_EXPAND",
    "STABLE_TORCH_LIBRARY", "STABLE_TORCH_LIBRARY_FRAGMENT",
}


class NativeImportSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    environment: str = Field(min_length=1)
    namespace: str = Field(pattern=r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$")
    registry_receiver: str = Field(default="ops", pattern=r"^[A-Za-z_]\w*$")
    registry_namespace_aliases: list[str] = Field(default_factory=list, max_length=8)
    registry_paths: list[str] = Field(min_length=1, max_length=12)
    reference_paths: list[str] = Field(min_length=1, max_length=12)
    dependency_revisions: dict[str, str] = Field(default_factory=dict)
    conditions: dict[str, bool] = Field(default_factory=dict)
    max_depth: int = Field(default=8, ge=1, le=16)
    max_files: int = Field(default=300, ge=1, le=1000)
    max_chains: int = Field(default=4, ge=1, le=12)

    @model_validator(mode="after")
    def validate_registry_paths(self):
        _validate_paths(self.registry_paths)
        _validate_paths(self.reference_paths)
        if not all(name.isidentifier() for name in self.registry_namespace_aliases):
            raise ValueError("native registry aliases must be identifiers")
        return self


def _registry(source, receiver, namespaces):
    tokens = [token for token in _GO_TOKEN.finditer(source) if not token.group().startswith(("//", "/*"))]
    words = [token.group() for token in tokens]
    prefix = [receiver, ".", "def", "("]
    for index in range(len(words) - 5):
        if (words[index] not in _REGISTRATION_BLOCKS or words[index + 2] not in namespaces
                or words[index + 1] != "(" or words[index + 3:index + 7] != [",", receiver, ")", "{"]):
            continue
        depth = 1
        for offset in range(index + 7, len(words)):
            if words[offset] == "{":
                depth += 1
            elif words[offset] == "}":
                depth -= 1
                if depth == 0:
                    break
            if words[offset:offset + len(prefix)] != prefix or offset + len(prefix) >= len(words):
                continue
            schema = offset + len(prefix)
            try:
                value = json.loads(words[schema])
            except ValueError:
                continue
            match = _SYMBOL.match(value) if isinstance(value, str) else None
            if match:
                yield match[1], source.count("\n", 0, tokens[schema].start()) + 1


def _symbol_reads(tree, namespace, registered, known):
    def predicate(node):
        if (isinstance(node, ast.Call) and ast.unparse(node.func) == "hasattr"
                and len(node.args) == 2 and not node.keywords and ast.unparse(node.args[0]) == namespace
                and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)):
            return node.args[1].value in registered
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            value = predicate(node.operand)
            return None if value is None else not value
        return _condition(node, known)

    def walk(node):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Try, ast.TryStar,
                             ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith,
                             ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            return
        if isinstance(node, (ast.If, ast.IfExp)):
            yield from walk(node.test)
            selected = predicate(node.test)
            if selected is not None:
                branch = node.body if selected else node.orelse
                for child in branch if isinstance(branch, list) else [branch]:
                    yield from walk(child)
            return
        if isinstance(node, ast.BoolOp):
            decisive = isinstance(node.op, ast.Or)
            for value in node.values:
                yield from walk(value)
                found = predicate(value)
                if found is None or found is decisive:
                    break
            return
        if isinstance(node, ast.Attribute) and ast.unparse(node.value) == namespace:
            yield node.attr, node.lineno
            return
        for child in ast.iter_child_nodes(node):
            yield from walk(child)

    return walk(tree)


def discover_native_imports(patch, repository, base, head, dependencies, spec, *, tracked, read, search):
    """Join new import edges, eager operator reads, and registered build symbols."""
    registries = {path: read(repository, head, path)
                  for path in dict.fromkeys([*spec.registry_paths, *spec.reference_paths])}
    namespaces = {spec.namespace.rsplit(".", 1)[1], *spec.registry_namespace_aliases}
    reference = {symbol: (path, line) for path in spec.reference_paths
                 for symbol, line in _registry(registries[path], spec.registry_receiver, namespaces)}
    registered = {symbol for path in spec.registry_paths
                  for symbol, _ in _registry(registries[path], spec.registry_receiver, namespaces)}
    if not registered or not reference:
        raise ValueError("native import scan requires literal registrations in both symbol tables")
    missing = reference.keys() - registered
    if not missing:
        return [], []

    base_paths = set(tracked(repository, base))
    base_imports = {}
    targets = {}
    candidates, definition_excerpts = {}, {}

    def entry(owner, node):
        if owner.path not in base_paths:
            return True
        if owner.path not in base_imports:
            try:
                tree = ast.parse(read(repository, base, owner.path))
            except SyntaxError:
                base_imports[owner.path] = None
            else:
                base_imports[owner.path] = {
                    name for item in _eager_imports(tree, spec.conditions)
                    for name in _imports(item, owner, include_members=False)
                }
        previous = base_imports[owner.path]
        return previous is not None and bool(set(_imports(node, owner, include_members=False)) - previous)

    def sink(item, lines):
        try:
            tree = ast.parse("".join(lines))
        except SyntaxError:
            return None
        matched = {name: line for name, line in reversed(list(_symbol_reads(
            tree, spec.namespace, registered, spec.conditions,
        ))) if name in missing}
        if matched:
            targets[item] = matched
            return min(matched.values())
        return None

    def route(owner, line, chain):
        target, at = chain[-1]
        key = owner, line, target
        if key in candidates:
            return
        symbols = sorted(targets[target], key=lambda name: (targets[target][name], name))
        candidates[key] = NativeImportCandidate(
            environment=spec.environment, anchor_path=owner.path, line=line, target_repository=target.repository,
            target_revision=target.revision, target_path=target.path, target_line=at, missing_symbols=symbols,
            registry_paths=spec.registry_paths,
        )
        for symbol in symbols:
            file, registry_line = reference[symbol]
            lines = registries[file].splitlines(keepends=True)
            start = max(0, registry_line - 4)
            text = "".join(lines[start:registry_line + 4])
            definition_excerpts[file, start, owner.path] = ReviewSourceExcerpt(
                repository=repository, revision=head, role="head", path=file, start_line=start + 1,
                text=text, sha256=sha256(text.encode()).hexdigest(), paths=[owner.path],
            )

    trace = ImportTraceSpec(
        anchors=[spec.namespace + "."], conditions=spec.conditions,
        max_files=spec.max_files, max_depth=spec.max_depth, max_chains=spec.max_chains,
    )
    sources = discover_import_context(
        patch, repository, head, dependencies, trace, tracked=tracked, read=read, search=search,
        select_sink=sink, on_route=route, is_entry=entry, uncaught_attribute_error=True,
    )
    return list(candidates.values()), sources + list(definition_excerpts.values())
