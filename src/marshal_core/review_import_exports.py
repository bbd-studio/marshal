"""Find explicit imports of Python names removed from tracked providers."""

import ast
from collections import defaultdict
from hashlib import sha256

from marshal_core.review_api import RemovedImportCandidate, ReviewSourceExcerpt
from marshal_core.review_import_context import _condition, _imports, _module, _required_imports, _terms
from marshal_core.review_patch_locations import patch_locations


def _names(target):
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for item in target.elts:
            yield from _names(item)


def _accepts_literal_registry(body):
    """Recognize the local lazy-loader pattern with a literal submodule map."""
    for function in body:
        if not isinstance(function, ast.FunctionDef) or function.name != "_attach":
            continue
        if "submod_attrs" not in {arg.arg for arg in function.args.args}:
            continue
        registry = any(
            isinstance(node, ast.Assign)
            and [ast.unparse(target) for target in node.targets] == ["attr_to_modules"]
            and ast.unparse(node.value) == "{attr: mod for mod, attrs in submod_attrs.items() for attr in attrs}"
            for node in function.body
        )
        return registry and any(
            isinstance(node, ast.FunctionDef) and node.name == "__getattr__"
            and any(isinstance(check, ast.Compare) and ast.unparse(check) == "name in attr_to_modules"
                    for check in ast.walk(node))
            for node in function.body
        )
    return False


def _lazy_bindings(value, literals, supported):
    if not supported or not isinstance(value, ast.Call) or ast.unparse(value.func) != "_attach":
        return None
    if len(value.args) != 1 or ast.unparse(value.args[0]) != "__name__":
        return None
    options = {kw.arg: kw.value for kw in value.keywords}
    if options.keys() != {"submodules", "submod_attrs"}:
        return None
    registry = options["submod_attrs"]
    if isinstance(registry, ast.Name):
        registry = literals.get(registry.id)
    try:
        submodules = ast.literal_eval(options["submodules"])
    except (ValueError, TypeError, SyntaxError):
        return None
    if not isinstance(registry, ast.Dict) or not isinstance(submodules, (list, tuple)):
        return None
    names = {}
    groups = set()
    for group, members in zip(registry.keys, registry.values, strict=True):
        if (not isinstance(group, ast.Constant) or not isinstance(group.value, str)
                or group.value in groups or not isinstance(members, (ast.List, ast.Tuple))):
            return None
        groups.add(group.value)
        for member in members.elts:
            if not isinstance(member, ast.Constant) or not isinstance(member.value, str):
                return None
            names[member.value] = member.lineno
    for name in submodules:
        if not isinstance(name, str):
            return None
        names[name] = options["submodules"].lineno
    return names


def _dynamic_write(node):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return False
    if isinstance(node, ast.Call):
        function = ast.unparse(node.func)
        if function in {"globals", "locals", "exec", "eval", "setattr", "delattr"}:
            return True
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
        if ast.unparse(node.value) == "sys.modules":
            return True
    return any(_dynamic_write(child) for child in ast.iter_child_nodes(node))


def _export_bindings(body, conditions, *, possible):
    names = {}
    literals = {}
    supported = _accepts_literal_registry(body)
    dynamic = False

    def visit(block, uncertain=False):
        nonlocal dynamic
        for statement in block:
            if _dynamic_write(statement):
                dynamic = True
            if isinstance(statement, ast.If):
                outcome = _condition(statement.test, conditions)
                if outcome is None:
                    if possible:
                        visit(statement.body, True)
                        visit(statement.orelse, True)
                else:
                    visit(statement.body if outcome else statement.orelse, uncertain)
                continue
            if isinstance(statement, (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.TryStar)):
                if possible:
                    for child in ast.iter_child_nodes(statement):
                        if isinstance(child, ast.stmt):
                            visit([child], True)
                        elif isinstance(child, ast.ExceptHandler):
                            visit(child.body, True)
                if isinstance(statement, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try, ast.TryStar)):
                    # Names assigned by loop and context-manager targets need separate binding analysis.
                    targets = [statement.target] if isinstance(statement, (ast.For, ast.AsyncFor)) else (
                        [item.optional_vars for item in statement.items if item.optional_vars]
                        if isinstance(statement, (ast.With, ast.AsyncWith)) else []
                    )
                    if possible:
                        for target in targets:
                            names.update((name, statement.lineno) for name in _names(target))
                continue
            if isinstance(statement, (ast.Match, ast.AugAssign)):
                dynamic = True
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bindings = [statement.name]
            elif isinstance(statement, (ast.Import, ast.ImportFrom)):
                if any(item.name == "*" for item in statement.names):
                    dynamic = True
                bindings = [item.asname or item.name.split(".")[0] for item in statement.names]
            elif isinstance(statement, ast.Assign):
                bindings = [name for target in statement.targets for name in _names(target)]
                for name in bindings:
                    if uncertain:
                        literals.pop(name, None)
                    else:
                        literals[name] = statement.value
                if "__getattr__" in bindings:
                    lazy = _lazy_bindings(statement.value, literals, supported) if not uncertain else None
                    if lazy is None:
                        dynamic = True
                    else:
                        names.update(lazy)
                    bindings.remove("__getattr__")
            elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
                bindings = list(_names(statement.target))
            elif isinstance(statement, ast.Delete) and not uncertain:
                for target in statement.targets:
                    for name in _names(target):
                        names.pop(name, None)
                        literals.pop(name, None)
                continue
            else:
                continue
            if "__getattr__" in bindings:
                dynamic = True
            names.update((name, statement.lineno) for name in bindings)

    visit(body)
    return None if dynamic else names


def discover_removed_exports(patch, repository, base, head, dependencies, spec, *, tracked, read, search):
    """Resolve unchanged eager callers against two pinned provider revisions."""
    snapshots = [(repository, head), *dependencies.items()]
    modules = defaultdict(list)
    by_path = {}
    previous = defaultdict(list)
    for path in tracked(repository, base):
        if path.endswith(".py") and (item := _module(repository, base, path)) is not None:
            previous[item.name].append(item)
    for repo, revision in snapshots:
        for path in tracked(repo, revision):
            if path.endswith(".py") and (item := _module(repo, revision, path)) is not None:
                modules[item.name].append(item)
                by_path[repo, revision, path] = item
    cache = {}
    excerpts = {}
    candidates = []
    available = {name.rsplit(".", drop)[0] for name in modules for drop in range(name.count(".") + 1)}

    def source(item):
        if item not in cache:
            if len(cache) >= spec.max_files:
                return None
            text = read(item.repository, item.revision, item.path)
            try:
                body = ast.parse(text).body
            except SyntaxError:
                cache[item] = None
            else:
                cache[item] = text.splitlines(keepends=True), body
        return cache[item]

    def add(item, line, anchor, role):
        start = max(0, line - 4)
        text = "".join(cache[item][0][start:line + 8])
        if text:
            excerpts[item, start, anchor] = ReviewSourceExcerpt(
                repository=item.repository, revision=item.revision, role=role,
                path=item.path, start_line=start + 1, text=text,
                sha256=sha256(text.encode()).hexdigest(), paths=[anchor],
            )

    for path, locations in patch_locations(patch).items():
        provider = by_path.get((repository, head, path))
        if provider is None or len(modules[provider.name]) != 1 or len(previous[provider.name]) != 1:
            continue
        [old] = previous[provider.name]
        old_source, new_source = source(old), source(provider)
        if old_source is None or new_source is None or old_source[0] == new_source[0]:
            continue
        before = _export_bindings(old_source[1], spec.conditions, possible=False)
        after = _export_bindings(new_source[1], spec.conditions, possible=True)
        if before is None or after is None:
            continue
        removed = {name for name in before.keys() - after.keys() if f"{provider.name}.{name}" not in available}
        if not removed:
            continue
        for repo, revision in snapshots:
            for caller_path in search(repo, revision, _terms(provider)):
                caller = by_path.get((repo, revision, caller_path))
                parsed = source(caller) if caller is not None else None
                if parsed is None:
                    continue
                for node in _required_imports(parsed[1], spec.conditions):
                    if not isinstance(node, ast.ImportFrom) or provider.name not in _imports(
                        node, caller, include_members=False,
                    ):
                        continue
                    for member in node.names:
                        if member.name not in removed:
                            continue
                        candidates.append(RemovedImportCandidate(
                            module=provider.name, member=member.name, removed_path=old.path,
                            former_revision=base, anchor_path=provider.path, caller_repository=repo,
                            caller_revision=revision, caller_path=caller.path, line=member.lineno,
                        ))
                        add(old, before[member.name], provider.path, "base")
                        nearest = min(locations, key=lambda line: abs(line - before[member.name]), default=1)
                        add(provider, nearest, provider.path, "head")
                        add(caller, member.lineno, provider.path, "head" if repo == repository else "dependency")
                        if len(candidates) >= spec.max_candidates:
                            return candidates, list(excerpts.values())
    return candidates, list(excerpts.values())
