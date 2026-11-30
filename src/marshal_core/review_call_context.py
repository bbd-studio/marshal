"""Check complete, statically resolved calls against changed keyword contracts."""

import ast
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from inspect import Parameter

from pydantic import BaseModel, ConfigDict, Field

from marshal_core.review_api import CallCompatibilityCandidate, ReviewSourceExcerpt
from marshal_core.review_import_context import _condition, _eager_imports, _imports, _module, _required_imports
from marshal_core.review_patch_locations import patch_locations
from marshal_core.review_python_boundaries import _defined_names, _nodes
from marshal_core.review_python_calls import PythonCallShape, _bind, _KEYWORD_KINDS, python_source_signature


class CallCompatibilitySpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    dependency_revisions: dict[str, str] = Field(default_factory=dict)
    conditions: dict[str, bool] = Field(default_factory=dict)
    max_files: int = Field(default=240, ge=1, le=1000)
    max_candidates: int = Field(default=24, ge=1, le=100)


def _written_names(body):
    written = {node.name for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    written.update(node.id for node in _nodes(body) if isinstance(node, ast.Name)
                   and isinstance(node.ctx, (ast.Store, ast.Del)))
    return written


def _imported_names(imports, module):
    bindings = defaultdict(set)
    for node in imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                bindings[alias.asname or root].add(alias.name if alias.asname else root)
        elif (provider := _imports(node, module, include_members=False)):
            for alias in node.names:
                if alias.name != "*":
                    bindings[alias.asname or alias.name].add(f"{provider[0]}.{alias.name}")
    return bindings


def _bindings(body, module, conditions):
    imports = list(_required_imports(body, conditions))
    for statement in body:
        if isinstance(statement, ast.Try) and statement.handlers and all(
            isinstance(handler.body[-1], ast.Raise) for handler in statement.handlers
        ):
            imports.extend(_required_imports(statement.body, conditions))
    bindings = _imported_names(imports, module)
    possible = _imported_names(_eager_imports(ast.Module(body=body), conditions), module)
    written = _written_names(body)
    return {name: next(iter(paths)) for name, paths in bindings.items()
            if len(paths | possible[name]) == 1 and name not in written}


def _literal_all(body):
    assignments = [node for node in body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets)]
    if len(assignments) != 1:
        return None
    try:
        values = ast.literal_eval(assignments[0].value)
    except (ValueError, SyntaxError):
        return None
    return values if isinstance(values, (list, tuple)) and all(isinstance(n, str) for n in values) else None


def _facade_bindings(body, facade, conditions, index, source):
    def star(node):
        return isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)

    required = [node for node in _required_imports(body, conditions) if star(node)]
    if set(required) != {node for node in _eager_imports(ast.Module(body=body), conditions) if star(node)}:
        return {}
    candidates = defaultdict(set)
    for name, target in _bindings(body, facade, conditions).items():
        candidates[name].add(target)
    for node in required:
        targets = _imports(node, facade, include_members=False)
        matches = index.get(targets[0], ()) if targets else ()
        imported = source(matches[0]) if len(matches) == 1 else None
        names = _literal_all(imported[1]) if imported is not None else None
        if names is None:
            return {}
        for name in names:
            candidates[name].add(f"{targets[0]}.{name}")
    written = _written_names(body)
    return {name: next(iter(paths)) for name, paths in candidates.items() if len(paths) == 1 and name not in written}


def _qualified(node, aliases):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and node.id in aliases:
        return ".".join([aliases[node.id], *reversed(parts)])
    return None


def _params(args):
    return {arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg] if arg is not None}


def _implicit_super(node):
    return (
        isinstance(node, ast.Attribute) and node.attr == "__init__" and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name) and node.value.func.id == "super"
        and not node.value.args and not node.value.keywords
    )


@dataclass(frozen=True)
class _Forwarder:
    provider: str
    defaults: tuple[str, ...]
    lines: tuple[int, ...]


def _module_statements(body, conditions, *, possible=False):
    for statement in body:
        if isinstance(statement, ast.If):
            value = _condition(statement.test, conditions)
            if value is True or value is None and possible:
                yield from _module_statements(statement.body, conditions, possible=possible)
            if value is False or value is None and possible:
                yield from _module_statements(statement.orelse, conditions, possible=possible)
        else:
            yield statement


def _forwarded_defaults(method):
    args = method.args
    if (len(args.posonlyargs) + len(args.args) != 1 or args.defaults or args.vararg or args.kwonlyargs
            or args.kwarg is None or method.decorator_list or "super" in _params(args)):
        return None
    statements = method.body
    if isinstance(statements[0], ast.Expr) and isinstance(statements[0].value, ast.Constant):
        if isinstance(statements[0].value.value, str):
            statements = statements[1:]
    if not statements or not isinstance(statements[-1], ast.Expr):
        return None
    target = statements[-1].value
    variable = args.kwarg.arg
    if (not isinstance(target, ast.Call) or not _implicit_super(target.func) or target.args
            or len(target.keywords) != 1 or target.keywords[0].arg is not None
            or not isinstance(target.keywords[0].value, ast.Name) or target.keywords[0].value.id != variable):
        return None
    defaults = []
    for statement in statements[:-1]:
        node = statement.value if isinstance(statement, ast.Expr) else None
        if (not isinstance(node, ast.Call) or ast.unparse(node.func) != f"{variable}.setdefault"
                or len(node.args) != 2 or node.keywords or not isinstance(node.args[0], ast.Constant)
                or not isinstance(node.args[0].value, str)):
            return None
        value = node.args[1]
        if not isinstance(value, (ast.Name, ast.Constant)):
            return None
        defaults.append(node.args[0].value)
    return tuple(defaults), target.lineno


def _wrapper_routes(body, aliases, conditions, public):
    possible = list(_module_statements(body, conditions, possible=True))
    written = Counter(name for statement in possible for name in _defined_names([statement]))
    visible = dict(aliases)
    routes = {}
    if "super" in written or "super" in aliases:
        return routes
    for node in _module_statements(body, conditions):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Name)):
            name = node.targets[0].id
            if written[name] == 1 and node.value.id in visible:
                visible[name] = visible[node.value.id]
            continue
        if (not isinstance(node, ast.ClassDef) or node.decorator_list or node.keywords
                or len(node.bases) != 1 or written[node.name] != 1 or node.name in aliases):
            continue
        parent = _qualified(node.bases[0], visible)
        if parent in public:
            prior = _Forwarder(parent, (), ())
        elif parent in routes:
            prior = routes[parent]
        else:
            continue
        declared = _defined_names(node.body)
        if "__new__" in declared:
            continue
        if "__init__" in declared:
            methods = [method for method in node.body if isinstance(method, ast.FunctionDef) and method.name == "__init__"]
            if len(methods) != 1 or any(
                isinstance(item, ast.Name) and item.id == "__init__" and isinstance(item.ctx, (ast.Store, ast.Del))
                for item in _nodes(node.body)
            ):
                continue
            forwarded = _forwarded_defaults(methods[0])
            if forwarded is None:
                continue
            defaults, line = forwarded
            route = _Forwarder(prior.provider, defaults + prior.defaults, (line, *prior.lines))
        else:
            route = prior
        if route.lines:
            # This private key can only be produced by an explicit same-module binding.
            key = f"@{node.name}"
            visible[node.name] = key
            routes[key] = route
    return {name: routes[key] for name, key in visible.items() if key in routes}


def _calls(body, aliases, *, inherited=None, local=(), type_guards=()):
    available = {key: value for key, value in aliases.items() if key not in local}
    for node in _nodes(body):
        if not isinstance(node, ast.Call):
            continue
        called = _qualified(node.func, available)
        if (
            called is None and type_guards and "isinstance" not in local
            and isinstance(node.func, ast.Name) and node.func.id == "isinstance"
            and len(node.args) == 2 and not node.keywords
            and not isinstance(node.args[0], ast.Starred)
        ):
            guarded = _qualified(node.args[1], available)
            if guarded in type_guards:
                called = guarded
        if called is None and inherited is not None and "super" not in local and "super" not in aliases:
            called = inherited if _implicit_super(node.func) else None
        if called is not None:
            yield called, node


def _call_sites(body, aliases, *, type_guards=()):
    defined = _defined_names(body)
    if "isinstance" in defined or "isinstance" in aliases:
        type_guards = ()
    yield from _calls(body, aliases, type_guards=type_guards)
    builtin_super = "super" not in defined
    for item in body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _calls(item.body, aliases, local=_params(item.args) | _defined_names(item.body),
                              type_guards=type_guards)
        elif isinstance(item, ast.ClassDef):
            parent = (_qualified(item.bases[0], aliases)
                      if builtin_super and len(item.bases) == 1 and not item.keywords else None)
            for method in item.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    inherited = parent if method.name == "__init__" and not method.decorator_list else None
                    yield from _calls(method.body, aliases, inherited=inherited,
                                      local=_params(method.args) | _defined_names(method.body),
                                      type_guards=type_guards)


def _definitions(body):
    for item in body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and not item.decorator_list:
            yield item.name, item, False
        elif isinstance(item, ast.ClassDef) and not item.decorator_list and not item.keywords:
            if any(isinstance(node, ast.FunctionDef) and node.name == "__new__" for node in item.body):
                continue
            for method in item.body:
                if isinstance(method, ast.FunctionDef) and method.name == "__init__" and not method.decorator_list:
                    yield f"{item.name}.__init__", method, True


def _removed_keywords(before, after):
    if any(p.kind is Parameter.VAR_KEYWORD for p in after.parameters.values()):
        return set()
    return (
        {n for n, p in before.parameters.items() if p.kind in _KEYWORD_KINDS}
        - {n for n, p in after.parameters.items() if p.kind in _KEYWORD_KINDS}
    )


def discover_call_compatibility(patch, repository, base, head, dependencies, spec, *, tracked, read, search):
    """Find direct or single-base constructor calls that now reject a named keyword."""
    snapshots = [(repository, head), *dependencies.items()]
    by_path, modules, previous = {}, defaultdict(list), defaultdict(list)
    for repo, revision in [*snapshots, (repository, base)]:
        for path in tracked(repo, revision):
            if path.endswith(".py") and (item := _module(repo, revision, path)) is not None:
                (previous if revision == base and repo == repository else modules)[item.name].append(item)
                by_path[repo, revision, path] = item
    cache = {}

    def source(item):
        if item not in cache:
            if len(cache) >= spec.max_files:
                return None
            text = read(item.repository, item.revision, item.path)
            try:
                cache[item] = text, ast.parse(text).body
            except SyntaxError:
                cache[item] = None
        return cache[item]

    candidates, excerpts = [], {}

    def add(item, line, anchor, role):
        start = max(0, line - 4)
        snippet = "".join(cache[item][0].splitlines(keepends=True)[start:line + 10])
        if snippet:
            excerpts[item, start, anchor] = ReviewSourceExcerpt(
                repository=item.repository, revision=item.revision, role=role, path=item.path, start_line=start + 1,
                text=snippet, sha256=sha256(snippet.encode()).hexdigest(), paths=[anchor],
            )

    for path in patch_locations(patch):
        item = by_path.get((repository, head, path))
        if item is None or len(previous[item.name]) != 1 or len(modules[item.name]) != 1:
            continue
        [old] = previous[item.name]
        a, b = source(old), source(item)
        if a is None or b is None or a[0] == b[0]:
            continue
        originals = {name: (node, constructor) for name, node, constructor in _definitions(a[1])}
        changed = {}
        for name, node, constructor in _definitions(b[1]):
            if name not in originals or originals[name][1] != constructor:
                continue
            try:
                before, after = (python_source_signature(text, name) for text in (a[0], b[0]))
            except ValueError:
                continue
            if constructor:
                before, after = (sig.replace(parameters=list(sig.parameters.values())[1:]) for sig in (before, after))
            removed = _removed_keywords(before, after)
            if removed:
                symbol = name.rsplit(".", 1)[0] if constructor else name
                changed[f"{item.name}.{symbol}"] = (before, after, removed, originals[name][0].lineno, node.lineno)
        if not changed:
            continue
        public = dict(changed)
        via = {}
        parts = item.name.split(".")
        for depth in range(1, len(parts)):
            prefix = ".".join(parts[:depth])
            for facade in modules[prefix]:
                if not facade.package or facade.repository != repository:
                    continue
                read_facade = source(facade)
                old_facades = previous.get(facade.name, ())
                old_facade = source(old_facades[0]) if len(old_facades) == 1 else None
                if read_facade is not None and old_facade is not None:
                    old_aliases = _facade_bindings(old_facade[1], old_facades[0], spec.conditions, previous, source)
                    for name, target in _facade_bindings(read_facade[1], facade, spec.conditions, modules, source).items():
                        if target in changed and old_aliases.get(name) == target:
                            public[f"{facade.name}.{name}"] = changed[target]
                            via[f"{facade.name}.{name}"] = facade
        terms = list(dict.fromkeys(name.rsplit(".", 1)[0] for name in public))
        for repo, revision in snapshots:
            for caller_path in search(repo, revision, terms):
                caller = by_path.get((repo, revision, caller_path))
                parsed = source(caller) if caller is not None else None
                if parsed is None:
                    continue
                aliases = _bindings(parsed[1], caller, spec.conditions)
                wrappers = _wrapper_routes(parsed[1], aliases, spec.conditions, public)
                wrapped = {f"@{name}": route for name, route in wrappers.items()}
                aliases.update({name: f"@{name}" for name in wrappers})
                for called, node in _call_sites(parsed[1], aliases):
                    route = wrapped.get(called)
                    if route is not None:
                        if node.args or _implicit_super(node.func):
                            continue
                        called = route.provider
                    if called not in public or any(isinstance(arg, ast.Starred) for arg in node.args):
                        continue
                    keywords = [keyword.arg for keyword in node.keywords]
                    if None in keywords or len(keywords) != len(set(keywords)):
                        continue
                    if route is not None:
                        keywords = list(dict.fromkeys([*keywords, *route.defaults]))
                    before, after, removed, old_line, new_line = public[called]
                    affected = removed.intersection(keywords)
                    if not affected:
                        continue
                    shape = PythonCallShape(id=called, title=called, positional_count=len(node.args),
                                            keywords=tuple(keywords))
                    if not _bind(before, shape)[0] or _bind(after, shape)[0]:
                        continue
                    candidates.append(CallCompatibilityCandidate(
                        callable=called, keywords=sorted(affected), anchor_path=path,
                        caller_repository=repo, caller_revision=revision, caller_path=caller.path, line=node.lineno,
                        forwarding_lines=list(route.lines) if route else [],
                    ))
                    add(old, old_line, path, "base")
                    add(item, new_line, path, "head")
                    if called in via:
                        add(via[called], 1, path, "head")
                    add(caller, node.lineno, path, "head" if repo == repository else "dependency")
                    if route is not None:
                        for line in route.lines:
                            add(caller, line, path, "head" if repo == repository else "dependency")
                    if len(candidates) >= spec.max_candidates:
                        return candidates, list(excerpts.values())
    return candidates, list(excerpts.values())
