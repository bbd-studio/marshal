"""Trace changed Python call arguments to writes and resolvable source methods."""

import ast
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256

from marshal_core.review_api import ReviewSourceExcerpt
from marshal_core.review_evidence import _git
from marshal_core.review_patch_locations import patch_locations


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _local_nodes(statements):
    for node in statements:
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        yield from _local_nodes(ast.iter_child_nodes(node))


def _self_field(node):
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
        return node.attr
    return None


def _assignments(method):
    for node in _local_nodes(method.body):
        if isinstance(node, ast.Assign):
            yield from ((target, node.value) for target in node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            yield node.target, node.value


def _roots(method, changed):
    for call in _local_nodes(method.body):
        if not isinstance(call, ast.Call):
            continue
        operands = [(value, None) for value in call.args] + [(arg.value, arg.arg) for arg in call.keywords]
        for operand, keyword in operands:
            if field := _self_field(operand):
                if any(line in changed for line in range(operand.lineno, operand.end_lineno + 1)):
                    yield field, call.func, keyword


def _forwards(method, argument):
    for node in _local_nodes(method.body):
        if isinstance(node, ast.Call) and any(
            isinstance(value, ast.Name) and value.id == argument
            for value in [*node.args, *(arg.value for arg in node.keywords)]
        ):
            yield node.lineno


def git_state_sources(checkout, patch, head, *, byte_limit):
    """Read bounded origins of instance state newly passed into changed calls."""
    if byte_limit < 500:
        return []
    locations = patch_locations(patch)
    changed_files = sorted(path for path in locations if path.endswith(".py"))

    @lru_cache
    def parse(path):
        try:
            target = f"{head}:{path}"
            if int(_git(checkout, "cat-file", "-s", target)) > 350_000:
                return None, []
            text = _git(checkout, "show", target)
            return ast.parse(text), text.splitlines(keepends=True)
        except (ValueError, SyntaxError, RecursionError):
            return None, []

    @lru_cache
    def resolve_methods(class_name, method_name):
        def matches(paths):
            found = []
            for path in paths:
                tree, _ = parse(path)
                if tree is None:
                    continue
                for owner in tree.body:
                    if isinstance(owner, ast.ClassDef) and owner.name == class_name:
                        found.extend((path, method) for method in owner.body
                                     if isinstance(method, _FUNCTIONS) and method.name == method_name)
            return found

        local = matches(changed_files)
        if local:
            return local[:1] if len(local) == 1 else []
        try:
            hits = _git(checkout, "grep", "-l", "-z", "-I", "-F", "-e", f"def {method_name}(",
                        head, "--", "*.py", allow_no_match=True)
        except ValueError:
            return []
        paths = [line.removeprefix(f"{head}:") for line in hits.split("\0") if line]
        if len(paths) > 15:
            return []
        found = matches(paths)
        return found if len(found) == 1 else []

    sources, seen = [], set()
    used_bytes = 0

    def add(path, method, anchor, focus=None):
        nonlocal used_bytes
        _, lines = parse(path)
        start = (max(method.lineno, focus - 16) if focus is not None else method.lineno)
        stop = min(method.end_lineno, start + 30)
        text = "".join(lines[start - 1:stop])[:2500]
        key = path, start, anchor
        cost = len(text.encode()) + len(path.encode()) + 110
        if key in seen or used_bytes + cost > byte_limit or not text:
            return
        seen.add(key)
        used_bytes += cost
        sources.append(ReviewSourceExcerpt(repository="local", revision=head, role="head", path=path, start_line=start,
                                          text=text, sha256=sha256(text.encode()).hexdigest(), paths=[anchor]))

    for path in changed_files:
        tree, _ = parse(path)
        if tree is None:
            continue
        changed = {line for line, kind in locations[path].items() if kind == "changed_line"}
        for owner in tree.body:
            if not isinstance(owner, ast.ClassDef):
                continue
            fields, receiver_types, roots = defaultdict(list), defaultdict(set), defaultdict(list)
            for method in owner.body:
                if not isinstance(method, _FUNCTIONS):
                    continue
                for root, consumer, keyword in _roots(method, changed):
                    roots[root].append((consumer, keyword))
                for target, value in _assignments(method):
                    if not (field := _self_field(target)):
                        continue
                    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id[:1].isupper():
                        receiver_types[field].add(value.func.id)
                    if method.name != "__init__" and not isinstance(value, ast.Constant):
                        fields[field].append((method, target.lineno))
            for root in sorted(roots.keys() & fields.keys())[:5]:
                for writer, line in fields[root][:2]:
                    add(path, writer, path, focus=line)
                    for statement in _local_nodes(writer.body):
                        if not isinstance(statement, ast.Call) or not isinstance(statement.func, ast.Attribute):
                            continue
                        receiver = receiver_types.get(_self_field(statement.func.value), set())
                        if len(receiver) == 1:
                            for provider, method in resolve_methods(next(iter(receiver)), statement.func.attr):
                                add(provider, method, path)
                    if len(sources) >= 12:
                        return sources[:12]
                for consumer, keyword in roots[root]:
                    if keyword is None or not isinstance(consumer, ast.Attribute):
                        continue
                    receiver = receiver_types.get(_self_field(consumer.value), set())
                    if len(receiver) == 1:
                        for provider, method in resolve_methods(next(iter(receiver)), consumer.attr):
                            for focus in list(_forwards(method, keyword))[:2]:
                                add(provider, method, path, focus=focus)
    return sources
