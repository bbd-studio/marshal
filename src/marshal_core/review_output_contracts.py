"""Trace declared dependency results into new output-buffer writes."""

import ast
from dataclasses import dataclass
from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field, model_validator

from marshal_core.review_api import OutputWriteCandidate, ReviewSourceExcerpt, _validate_paths
from marshal_core.review_import_context import _condition
from marshal_core.review_patch_locations import patch_locations


class OutputContractSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)

    @model_validator(mode="after")
    def validate_range(self):
        _validate_paths([self.path])
        if self.end_line < self.start_line:
            raise ValueError("output contract excerpt end must follow its start")
        return self


class ReadOnlyOutputContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    producer: str = Field(pattern=r"^\w+(\.\w+)+$")
    attribute: str | None = Field(default=None, pattern=r"^\w+$")
    writers: list[str] = Field(min_length=1)
    repository: str = Field(pattern=r"^\S+$")
    revision: str = Field(pattern=r"^\S+$")
    environment: str = Field(min_length=1)
    sources: list[OutputContractSource] = Field(min_length=1, max_length=10)


class OutputWriteSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    contracts: list[ReadOnlyOutputContract] = Field(min_length=1, max_length=20)
    max_candidates: int = Field(default=20, ge=1, le=200)


@dataclass(frozen=True)
class _Origin:
    contract: int
    line: int


def _qualified(node, state):
    if isinstance(node, ast.Name):
        name = state.get(node.id)
        return name if isinstance(name, str) else None
    if isinstance(node, ast.Attribute) and (prefix := _qualified(node.value, state)):
        return f"{prefix}.{node.attr}"
    return None


def _origin(node, state, contracts):
    if isinstance(node, ast.Name):
        binding = state.get(node.id)
        return binding if isinstance(binding, _Origin) else None
    attribute = node.attr if isinstance(node, ast.Attribute) else None
    call = node.value if attribute is not None else node
    if not isinstance(call, ast.Call) or not (name := _qualified(call.func, state)):
        return None
    return next((_Origin(index, call.lineno) for index, contract in enumerate(contracts)
                 if (contract.producer, contract.attribute) == (name, attribute)), None)


def _import_bindings(statement, state):
    for alias in statement.names:
        if alias.name == "*":
            state.clear()
        elif isinstance(statement, ast.Import):
            first = alias.name.split(".")[0]
            state[alias.asname or first] = alias.name if alias.asname else first
        else:
            name = alias.asname or alias.name
            state.pop(name, None)
            if statement.level == 0 and statement.module:
                state[name] = f"{statement.module}.{alias.name}"


def _invalidate(statement, state):
    for node in ast.walk(statement):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            state.pop(node.id, None)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                state.pop(alias.asname or alias.name.split(".")[0], None)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
            state.pop(node.name, None)


def _writeable_guard(test):
    positive = not (isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not))
    if not positive:
        test = test.operand
    if (isinstance(test, ast.Attribute) and test.attr == "writeable"
            and isinstance(test.value, ast.Attribute) and test.value.attr == "flags"
            and isinstance(test.value.value, ast.Name)):
        return test.value.value.id, positive
    return None, positive


def _block(body, state, contracts, writable=frozenset()):
    for statement in body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            _import_bindings(statement, state)
            continue
        if isinstance(statement, ast.If):
            condition = _condition(statement.test, {})
            if condition is not None:
                yield from _block(statement.body if condition else statement.orelse, state, contracts, writable)
                continue
            yes, no = state.copy(), state.copy()
            guard, positive = _writeable_guard(statement.test)
            origin = state.get(guard)
            guarded = writable | {origin} if isinstance(origin, _Origin) else writable
            yield from _block(statement.body, yes, contracts, guarded if positive else writable)
            yield from _block(statement.orelse, no, contracts, writable if positive else guarded)
            state.clear()
            state.update((key, value) for key, value in yes.items() if value == no.get(key))
            continue
        value = (statement.value if isinstance(statement, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Return))
                 else None)
        if isinstance(value, ast.Call) and (writer := _qualified(value.func, state)):
            for keyword in value.keywords:
                if keyword.arg != "out":
                    continue
                targets = keyword.value.elts if isinstance(keyword.value, ast.Tuple) else [keyword.value]
                for target in targets:
                    origin = _origin(target, state, contracts)
                    if origin is not None and origin not in writable and writer in contracts[origin.contract].writers:
                        yield value, keyword, writer, origin
        if isinstance(statement, (ast.Return, ast.Raise)):
            return
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            state.pop(statement.name, None)
            continue
        binding = _origin(value, state, contracts) or _qualified(value, state)
        _invalidate(statement, state)
        targets = statement.targets if isinstance(statement, ast.Assign) else (
            [statement.target] if isinstance(statement, ast.AnnAssign) else ()
        )
        for target in targets:
            if binding is not None and isinstance(target, ast.Name):
                state[target.id] = binding


def _writes(code, contracts):
    try:
        body = ast.parse(code).body
    except SyntaxError:
        return
    globals_ = {}
    for site in _block(body, globals_, contracts):
        yield "", site
    for function in body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        state = globals_.copy()
        for arg in ast.walk(function.args):
            if isinstance(arg, ast.arg):
                state.pop(arg.arg, None)
        for site in _block(function.body, state, contracts):
            yield function.name, site


def discover_output_writes(patch, repository, base, head, spec, *, tracked, read, resolve):
    """Find new calls that pass a declared read-only result as an explicit out buffer."""
    candidates, excerpts = [], {}
    before_paths, after_paths = set(tracked(repository, base)), set(tracked(repository, head))

    def add(repo, revision, role, path, code, start, end, anchor):
        excerpt = "".join(code.splitlines(keepends=True)[start - 1:end])
        key = repo, revision, path, start, end, anchor
        excerpts[key] = ReviewSourceExcerpt(
            repository=repo, revision=revision, role=role, path=path, start_line=start, text=excerpt,
            sha256=sha256(excerpt.encode()).hexdigest(), paths=[anchor],
        )

    for path, locations in patch_locations(patch).items():
        if not path.endswith(".py") or path not in after_paths or not locations:
            continue
        before = read(repository, base, path) if path in before_paths else ""
        after = read(repository, head, path)
        previous = {(scope, ast.dump(call), origin.contract)
                    for scope, (call, _, _, origin) in _writes(before, spec.contracts)}
        reported = set()
        for scope, (call, keyword, writer, origin) in _writes(after, spec.contracts):
            anchor = keyword.lineno if locations.get(keyword.lineno) == "changed_line" else call.lineno
            if locations.get(anchor) != "changed_line" or (scope, ast.dump(call), origin.contract) in previous:
                continue
            if (anchor, origin.contract) in reported:
                continue
            reported.add((anchor, origin.contract))
            contract = spec.contracts[origin.contract]
            revision = resolve(contract.repository, contract.revision)
            candidates.append(OutputWriteCandidate(
                anchor_path=path, line=anchor, producer_line=origin.line, producer=contract.producer,
                attribute=contract.attribute, writer=writer, environment=contract.environment,
                dependency_repository=contract.repository, dependency_revision=revision,
            ))
            for start, end in ((max(1, origin.line - 2), origin.line + 4), (max(1, anchor - 2), anchor + 2)):
                add(repository, head, "head", path, after, start, end, path)
            for source in contract.sources:
                code = read(contract.repository, revision, source.path)
                if source.end_line > len(code.splitlines()):
                    raise ValueError(f"output contract excerpt exceeds the length of {source.path}")
                add(contract.repository, revision, "dependency", source.path, code, source.start_line, source.end_line, path)
            if len(candidates) == spec.max_candidates:
                return candidates, list(excerpts.values())
    return candidates, list(excerpts.values())
