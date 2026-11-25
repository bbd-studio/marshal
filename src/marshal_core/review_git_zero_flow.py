"""Find bounded source-level paths from newly returned zero to a denominator."""

import ast
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import PurePosixPath

from marshal_core.review_api import ReviewSourceExcerpt
from marshal_core.review_patch_locations import patch_locations


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)


def _zero(node):
    return isinstance(node, ast.Constant) and type(node.value) is int and node.value == 0


def _nodes(body):
    for node in body:
        if not isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
            yield node
            if isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
                yield from _nodes(node.body if node.test.value else node.orelse)
            else:
                yield from _nodes(ast.iter_child_nodes(node))


def _module_name(path):
    pieces = list(PurePosixPath(path).with_suffix("").parts)
    if len(pieces) > 1 and pieces[0] in {"src", "python"}:
        pieces.pop(0)
    if pieces[-1] == "__init__":
        pieces.pop()
    return ".".join(pieces)


@dataclass(frozen=True)
class _Function:
    path: str
    module: str
    owner: str
    node: ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class _Zero:
    sequence: bool
    trace: tuple[tuple[str, int, str], ...]

    def step(self, path, line, reason, *, sequence=None):
        event = path, line, reason
        return _Zero(self.sequence if sequence is None else sequence,
                     self.trace if event == self.trace[-1] or len(self.trace) >= 15 else (*self.trace, event))


def _definitions(tree, path):
    module = _module_name(path)
    for node in tree.body:
        if isinstance(node, _FUNCTIONS):
            yield _Function(path, module, "", node)
        elif isinstance(node, ast.ClassDef):
            for member in node.body:
                if isinstance(member, _FUNCTIONS):
                    yield _Function(path, module, node.name, member)


def _imports(tree, path):
    names = {}
    module = _module_name(path).split(".")
    package = module if path.endswith("/__init__.py") else module[:-1]
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            if node.level > len(package):
                continue
            prefix = package[:len(package) - node.level + 1] if node.level else []
            source = ".".join([*prefix, *([node.module] if node.module else [])])
            names.update({alias.asname or alias.name: f"{source}.{alias.name}" for alias in node.names
                          if alias.name != "*"})
        elif isinstance(node, ast.Import):
            names.update({alias.asname or alias.name.split(".")[0]:
                          alias.name if alias.asname else alias.name.split(".")[0] for alias in node.names})
    return names


def _attribute(node):
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
        return node.attr
    return None


def _survives_zero(test, name):
    """Return the truth value at zero for guards the analyzer recognizes."""
    if isinstance(test, ast.Name) and test.id == name:
        return False
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        value = _survives_zero(test.operand, name)
        return None if value is None else not value
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1
            and isinstance(test.left, ast.Name) and test.left.id == name and _zero(test.comparators[0])):
        return None
    if isinstance(test.ops[0], (ast.Gt, ast.Lt, ast.NotEq, ast.IsNot)):
        return False
    if isinstance(test.ops[0], (ast.GtE, ast.LtE, ast.Eq, ast.Is)):
        return True
    return None


def _condition(env, test, truth):
    return {name: value for name, value in env.items()
            if value.sequence or _survives_zero(test, name) in {None, truth}}


class _Flow:
    def __init__(self, functions, imports):
        self.functions = functions
        self.imports = imports
        self.targets = defaultdict(list)
        self.parameters = defaultdict(dict)
        self.fields = defaultdict(dict)
        self.returns = {}
        self.sinks = {}
        for function in functions:
            label = ".".join(filter(None, (function.module, function.owner, function.node.name)))
            self.targets[label].append(function)
            if function.owner and function.node.name == "__init__":
                self.targets[f"{function.module}.{function.owner}"].append(function)

    def callee(self, function, node, local_names):
        imports = self.imports[function.path]
        if isinstance(node, ast.Name) and node.id not in local_names:
            name = imports.get(node.id, f"{function.module}.{node.id}")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner = node.value.id
            if owner == "self" and function.owner:
                name = f"{function.module}.{function.owner}.{node.attr}"
            elif owner in imports and owner not in local_names:
                name = f"{imports[owner]}.{node.attr}"
            else:
                return None
        else:
            return None
        matches = self.targets.get(name, [])
        return matches[0] if len(matches) == 1 else None

    def run(self, function):
        path = function.path
        owner = (function.path, function.owner)
        names = {node.id for node in _nodes(function.node.body) if isinstance(node, ast.Name)
                 and isinstance(node.ctx, ast.Store)} | {arg.arg for arg in ast.walk(function.node.args)
                                                        if isinstance(arg, ast.arg)}

        def expr(node, env):
            if isinstance(node, ast.Name):
                return env.get(node.id)
            if field := _attribute(node):
                return env.get(f"self.{field}")
            if isinstance(node, ast.BinOp):
                value = expr(node.right, env)
                if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and value and not value.sequence:
                    self.sinks.setdefault((path, node.lineno, value.trace[0]), value.step(path, node.lineno, "denominator"))
                expr(node.left, env)
                return None
            if isinstance(node, ast.Call):
                values = [expr(arg, env) for arg in node.args]
                keywords = {arg.arg: expr(arg.value, env) for arg in node.keywords}
                if isinstance(node.func, ast.Name) and node.func.id in {"list", "tuple"} and (
                    node.func.id not in names and node.func.id not in self.imports[path]
                ) and len(values) == 1 and values[0] and values[0].sequence and not keywords:
                    return values[0]
                target = self.callee(function, node.func, names)
                if target:
                    signature = target.node.args
                    positional = [arg.arg for arg in [*signature.posonlyargs, *signature.args]]
                    if target.owner:
                        positional = positional[1:]
                    accepted = {arg.arg for arg in [*signature.args, *signature.kwonlyargs]}
                    if not (any(isinstance(arg, ast.Starred) for arg in node.args) or None in keywords
                            or len(values) > len(positional) or set(keywords) - accepted
                            or set(keywords) & set(positional[:len(values)])):
                        for name, value in [*zip(positional, values), *keywords.items()]:
                            if value:
                                self.parameters[target].setdefault(name, value.step(path, node.lineno, f"argument {name}"))
                        if value := self.returns.get(target):
                            return value.step(path, node.lineno, f"read return from {target.node.name}")
                return None
            if isinstance(node, _COMPREHENSIONS):
                scope = env.copy()
                for generator in node.generators:
                    value = expr(generator.iter, scope)
                    if isinstance(generator.target, ast.Name):
                        name = generator.target.id
                        scope.pop(name, None)
                        if value and value.sequence and not any(_survives_zero(test, name) is False for test in generator.ifs):
                            scope[name] = value.step(path, node.lineno, "iterate elements", sequence=False)
                if isinstance(node, ast.DictComp):
                    expr(node.key, scope)
                    expr(node.value, scope)
                    return None
                value = expr(node.elt, scope)
                return value.step(path, node.lineno, "collect elements", sequence=True) if value and not value.sequence else None
            if isinstance(node, (ast.List, ast.Tuple)):
                values = [expr(element, env) for element in node.elts]
                value = next((value for value in values if value and not value.sequence), None)
                return value.step(path, node.lineno, "collect elements", sequence=True) if value else None
            if isinstance(node, ast.BoolOp):
                scope = env
                values = []
                for item in node.values:
                    values.append(expr(item, scope))
                    scope = _condition(scope, item, isinstance(node.op, ast.And))
                return next((value for pos, value in enumerate(values) if value and (
                    not isinstance(node.op, ast.Or) or value.sequence or pos == len(values) - 1
                )), None)
            if isinstance(node, ast.IfExp):
                left = expr(node.body, _condition(env, node.test, True))
                right = expr(node.orelse, _condition(env, node.test, False))
                return left or right
            if not isinstance(node, (ast.Lambda, *_FUNCTIONS, ast.ClassDef)):
                for child in ast.iter_child_nodes(node):
                    expr(child, env)
            return None

        def block(statements, env):
            for node in statements:
                if isinstance(node, ast.If):
                    branches = []
                    for truth, body in ((True, node.body), (False, node.orelse)):
                        if isinstance(node.test, ast.Constant) and bool(node.test.value) != truth:
                            continue
                        narrowed = _condition(env, node.test, truth)
                        if block(body, narrowed):
                            branches.append(narrowed)
                    if not branches:
                        return False
                    env.clear()
                    for branch in branches:
                        env.update(branch)
                elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    value = expr(node.value, env)
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        field = _attribute(target)
                        name = target.id if isinstance(target, ast.Name) else f"self.{field}" if field else None
                        if name:
                            env.pop(name, None)
                            if value:
                                marked = value.step(path, node.lineno, f"assign {name}")
                                env[name] = marked
                                if field and function.owner and function.node.name == "__init__":
                                    self.fields[owner].setdefault(name, marked)
                elif isinstance(node, ast.Return):
                    if node.value is not None and (value := expr(node.value, env)):
                        self.returns.setdefault(function, value.step(path, node.lineno, "return"))
                    return False
                elif isinstance(node, ast.Assert):
                    narrowed = _condition(env, node.test, True)
                    env.clear()
                    env.update(narrowed)
                elif isinstance(node, ast.Expr):
                    expr(node, env)
                elif isinstance(node, (ast.Raise, ast.Break, ast.Continue)):
                    return False
            return True

        fields = {} if function.node.name == "__init__" else self.fields[owner]
        block(function.node.body, {**fields, **self.parameters[function]})


def git_zero_flows(patch, *, paths, read, head, callers=None):
    """Return static candidates and pinned excerpts without running repository code."""
    locations = patch_locations(patch)

    @lru_cache
    def tree(side, path):
        try:
            lines = read(side, path)
            return ast.parse("".join(lines)), lines
        except (OSError, ValueError, SyntaxError, RecursionError):
            return None, []

    seeds = {}
    for path, locations_at_path in locations.items():
        if not path.endswith(".py") or set(PurePosixPath(path).parts) & {"test", "tests", "_private_tests"}:
            continue
        current, _ = tree("head", path)
        if current is None:
            continue
        old, _ = tree("base", path)
        previous = {(item.owner, item.node.name) for item in _definitions(old, path)
                    if any(isinstance(node, ast.Return) and _zero(node.value) for node in _nodes(item.node.body))} if old else set()
        for item in _definitions(current, path):
            if (item.owner, item.node.name) in previous:
                continue
            for node in _nodes(item.node.body):
                if isinstance(node, ast.Return) and _zero(node.value) and locations_at_path.get(node.lineno) == "changed_line":
                    seeds.setdefault(item, _Zero(False, ((path, node.lineno, "new return 0"),)))
    if not seeds:
        return [], []

    folders = {str(PurePosixPath(item.path).parent) for item in seeds}
    accessible = sorted(path for path in paths if path.endswith(".py") and str(PurePosixPath(path).parent) in folders)
    if callers is not None:
        symbols = sorted({item.node.name for item in seeds if not item.owner})[:8]
        matches = [path for symbol in symbols for path in callers(symbol)[:12]]
        accessible = list(dict.fromkeys([*(item.path for item in seeds), *matches, *accessible]))
    accessible = [path for path in accessible if not set(PurePosixPath(path).parts) & {"test", "tests", "_private_tests"}][:70]
    functions, imported = [], {}
    for path in accessible:
        parsed, _ = tree("head", path)
        if parsed:
            functions.extend(_definitions(parsed, path))
            imported[path] = _imports(parsed, path)
    if len(functions) > 1800:
        return [], []
    flow = _Flow(functions, imported)
    by_location = {(fn.path, fn.node.lineno): fn for fn in functions}
    for item, mark in seeds.items():
        fn = by_location.get((item.path, item.node.lineno))
        if fn:
            flow.returns[fn] = mark
    for _ in range(10):
        size = len(flow.returns) + len(flow.sinks) + sum(map(len, flow.parameters.values())) + sum(map(len, flow.fields.values()))
        for function in functions:
            flow.run(function)
        if size == (len(flow.returns) + len(flow.sinks) + sum(map(len, flow.parameters.values())) + sum(map(len, flow.fields.values()))):
            break

    candidates, snippets = [], {}
    for (path, line, origin), value in sorted(flow.sinks.items())[:8]:
        proof = [{"path": file, "line": at, "step": reason} for file, at, reason in value.trace]
        candidates.append({"kind":"zero_denominator", "source": proof[0], "sink": {"path": path, "line": line},
                           "trace": proof, "status":"static_candidate"})
        for file, at, _ in value.trace:
            _, lines = tree("head", file)
            start = max(1, at-3)
            text = "".join(lines[start-1:at+4])
            snippets[file, start, origin[0]] = ReviewSourceExcerpt(
                repository="local", revision=head, role="head", path=file, start_line=start,
                text=text, sha256=sha256(text.encode()).hexdigest(), paths=[origin[0]],
            )
    return candidates, list(snippets.values())
