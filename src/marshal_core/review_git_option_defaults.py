"""Find mismatched omitted-option defaults across related Python modules."""

import ast
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import PurePosixPath

from marshal_core.review_api import ReviewSourceExcerpt
from marshal_core.review_patch_locations import patch_locations


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_UNKNOWN = object()


@dataclass(frozen=True)
class _Value:
    value: object
    keys: frozenset[str] = frozenset()


def _string(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _functions(body, prefix=()):
    for node in body:
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            name = (*prefix, node.name)
            if isinstance(node, _FUNCTIONS) and node.args.kwarg:
                yield name, node
            yield from _functions(node.body, name)


def _omitted_keys(node, receiver):
    tests = node.values if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And) else [node]
    keys = set()
    for test in tests:
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.NotIn)
                and isinstance(test.comparators[0], ast.Name) and test.comparators[0].id == receiver):
            return set()
        if not (key := _string(test.left)):
            return set()
        keys.add(key)
    return keys


def _value(node, env, flags, *, effects=True):
    def evaluate(child):
        return _value(child, env, flags, effects=effects)

    if isinstance(node, ast.Constant) and (node.value is None or isinstance(node.value, (str, bool))):
        return _Value(node.value)
    if isinstance(node, ast.Name):
        return env.get(node.id, _Value(_UNKNOWN))
    if isinstance(node, ast.Dict) and not node.keys:
        return _Value({})
    if isinstance(node, ast.Call) and not node.keywords:
        if isinstance(node.func, ast.Name) and node.func.id == "bool" and "bool" not in env and len(node.args) == 1:
            arg = evaluate(node.args[0])
            if arg.value is not _UNKNOWN:
                return _Value(bool(arg.value), arg.keys)
        if (isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "pop"}
                and 1 <= len(node.args) <= 2 and (key := _string(node.args[0]))):
            container = evaluate(node.func.value)
            if isinstance(container.value, dict):
                default = evaluate(node.args[1]).value if len(node.args) == 2 else (
                    _UNKNOWN if node.func.attr == "pop" else None
                )
                value = (container.value.pop(key, default) if effects and node.func.attr == "pop"
                         else container.value.get(key, default))
                return _Value(value, frozenset({key} & flags))
    if isinstance(node, ast.BoolOp):
        use_true = isinstance(node.op, ast.Or)
        selected, keys = None, set()
        for index, part in enumerate(node.values):
            # Read provenance of later alternatives without applying their effects.
            item = _value(part, env, flags, effects=effects and selected is None)
            keys.update(item.keys)
            if selected is None:
                if item.value is _UNKNOWN:
                    return item
                if bool(item.value) == use_true or index == len(node.values) - 1:
                    selected = item
        return _Value(selected.value, frozenset(keys))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        item = evaluate(node.operand)
        if item.value is not _UNKNOWN:
            return _Value(not item.value, item.keys)
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        lhs, rhs = evaluate(node.left), evaluate(node.comparators[0])
        if lhs.value is not _UNKNOWN and rhs.value is not _UNKNOWN:
            op = node.ops[0]
            if isinstance(op, (ast.In, ast.NotIn)) and isinstance(lhs.value, str) and isinstance(rhs.value, dict):
                present = lhs.value in rhs.value
                return _Value(present if isinstance(op, ast.In) else not present, frozenset({lhs.value} & flags))
            if isinstance(op, (ast.Eq, ast.NotEq)):
                same = lhs.value == rhs.value
                return _Value(same if isinstance(op, ast.Eq) else not same, lhs.keys | rhs.keys)
    return _Value(_UNKNOWN)


def _decisions(function, flags, options):
    env = {arg.arg: _Value(_UNKNOWN) for arg in ast.walk(function.args) if isinstance(arg, ast.arg)}
    env[function.args.kwarg.arg] = _Value(options)
    observations = {}

    def visit(body, guard=frozenset()):
        for node in body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                result = _value(node.value, env, flags)
                value = _Value(result.value, result.keys | guard)
                env[name] = value
                observations[name] = (node.lineno, value)
            elif isinstance(node, ast.If):
                result = _value(node.test, env, flags)
                if result.value is not _UNKNOWN:
                    if not visit(node.body if result.value else node.orelse, guard | result.keys):
                        return False
                else:
                    for child in ast.walk(node):
                        if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del)):
                            env.pop(child.id, None)
                            observations.pop(child.id, None)
            elif isinstance(node, (ast.Return, ast.Raise)):
                return False
        return True

    visit(function.body)
    return observations


def _paired_decisions(function, flags, expected):
    wrappers = sorted({
        key for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "pop" and isinstance(node.func.value, ast.Name)
        and node.func.value.id == function.args.kwarg.arg and node.args
        and (key := _string(node.args[0])) and key not in flags
    })[:4]
    for wrapper in [None, *wrappers]:
        on = dict.fromkeys(flags, True)
        off = dict.fromkeys(flags, False)
        samples = [_decisions(function, flags, opts) for opts in (
            {}, {wrapper: on} if wrapper else on, {wrapper: off} if wrapper else off,
        )]
        absent, enabled, disabled = samples
        for name, (line, value) in absent.items():
            if (value.keys != flags or value.value is not expected
                    or name not in enabled or name not in disabled):
                continue
            if enabled[name][1] == _Value(True, flags) and disabled[name][1] == _Value(False, flags):
                yield name, line


def git_option_defaults(patch, *, paths, read, base, head):
    """Compare shared boolean controls after a new omitted-key override."""
    modified = patch_locations(patch)

    @lru_cache
    def parse(side, path):
        try:
            lines = read(side, path)
            return ast.parse("".join(lines)), lines
        except (OSError, ValueError, SyntaxError, RecursionError):
            return ast.Module(body=[], type_ignores=[]), []

    def python_code(path):
        return path.endswith(".py") and not set(PurePosixPath(path).parts) & {"test", "tests"}

    by_name = {}
    for path in sorted(paths):
        if python_code(path) and path not in modified:
            by_name.setdefault(PurePosixPath(path).name, []).append(path)

    candidates, excerpts, seen = [], {}, set()

    def excerpt(side, path, line, anchor):
        _, lines = parse(side, path)
        first = max(1, line - 4)
        text = "".join(lines[first - 1:line + 6])
        if text:
            excerpts[side, path, first, anchor] = ReviewSourceExcerpt(
                repository="local", revision=base if side == "base" else head, role=side,
                path=path, start_line=first, text=text, sha256=sha256(text.encode()).hexdigest(), paths=[anchor],
            )

    for path, locations in modified.items():
        if not python_code(path) or not (peers := by_name.get(PurePosixPath(path).name)):
            continue
        before = dict(_functions(parse("base", path)[0].body))
        for key, function in _functions(parse("head", path)[0].body):
            old_func = before.get(key)
            if not old_func:
                continue
            for branch in function.body:
                if not isinstance(branch, ast.If) or not (flags := _omitted_keys(branch.test, function.args.kwarg.arg)):
                    continue
                if len(flags) > 4:
                    continue
                flags = frozenset(flags)
                for assign in branch.body:
                    if (not isinstance(assign, ast.Assign) or len(assign.targets) != 1
                            or not isinstance(assign.targets[0], ast.Name) or not isinstance(assign.value, ast.Constant)
                            or type(assign.value.value) is not bool or locations.get(assign.lineno) != "changed_line"):
                        continue
                    new = assign.value.value
                    name = assign.targets[0].id
                    if (name, assign.lineno) not in _paired_decisions(function, flags, new):
                        continue
                    old = next(_paired_decisions(old_func, flags, not new), None)
                    if not old:
                        continue
                    for peer in peers[:18]:
                        parsed, lines = parse("head", peer)
                        content = "".join(lines)
                        if not all(flag in content for flag in flags) or lines != parse("base", peer)[1]:
                            continue
                        for peer_key, consumer in _functions(parsed.body):
                            previous = next(_paired_decisions(consumer, flags, not new), None)
                            dedup = path, assign.lineno, peer, peer_key
                            if not previous or dedup in seen:
                                continue
                            seen.add(dedup)
                            candidates.append({
                                "kind": "shared_option_default_mismatch", "status": "static_candidate",
                                "keys": sorted(flags), "previous_default": not new, "new_default": new,
                                "changed": {"path": path, "line": assign.lineno, "function": ".".join(key)},
                                "unchanged": {"path": peer, "line": previous[1], "function": ".".join(peer_key)},
                            })
                            excerpt("base", path, old[1], path)
                            excerpt("head", path, assign.lineno, path)
                            excerpt("head", peer, previous[1], path)
                            if len(candidates) == 8:
                                return candidates, list(excerpts.values())
    return candidates, list(excerpts.values())
