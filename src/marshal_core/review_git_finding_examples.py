"""Check highlighted Python call examples against pinned public declarations."""

import ast
import re

from marshal_core.review_python_calls import PythonCallShape, _bind, python_source_signature


_CODE = re.compile(r"(?<!`)\`([^`\n]{1,800})\`(?!`)")
_FUNCTION_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _qualified(node):
    suffix = []
    while isinstance(node, ast.Attribute):
        suffix.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and suffix:
        return [node.id, *reversed(suffix)]
    return None


def _parent_binding(constructor, owner, classes):
    if constructor.args.kwarg is None or owner.keywords or len(owner.bases) != 1:
        return None
    base = owner.bases[0]
    if not isinstance(base, ast.Name) or base.id not in classes:
        return None
    body = constructor.body[1:] if ast.get_docstring(constructor) is not None else constructor.body
    first = body[0] if body else None
    call = first.value if isinstance(first, ast.Expr) else None
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr == "__init__" and isinstance(call.func.value, ast.Call)):
        return None
    receiver = call.func.value
    if not (isinstance(receiver.func, ast.Name) and receiver.func.id == "super"
            and not receiver.args and not receiver.keywords):
        return None
    if any(isinstance(argument, ast.Starred) for argument in call.args):
        return None
    unpacked = [item.value for item in call.keywords if item.arg is None]
    if len(unpacked) != 1 or not isinstance(unpacked[0], ast.Name) or (
        unpacked[0].id != constructor.args.kwarg.arg
    ):
        return None
    parent = classes[base.id]
    methods = [method for method in parent.body if isinstance(method, _FUNCTION_TYPES)
               and method.name == "__init__"]
    if parent.decorator_list or len(methods) != 1 or methods[0].decorator_list:
        return None
    signature = python_source_signature(ast.unparse(methods[0]), "__init__")
    return signature, methods[0].lineno, len(call.args) + 1, tuple(
        item.arg for item in call.keywords if item.arg is not None
    )


def _signatures(path, text, member):
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}

    def inspect(statements):
        for node in statements:
            choices = []
            skip = 0
            owner = None
            if isinstance(node, ast.If) and path.endswith(".pyi"):
                yield from inspect(node.body)
                yield from inspect(node.orelse)
            elif isinstance(node, _FUNCTION_TYPES) and node.name == member:
                choices.append(node)
            elif isinstance(node, ast.ClassDef) and node.name == member and not node.decorator_list:
                skip = 1
                owner = node
                choices.extend(method for method in node.body if isinstance(method, _FUNCTION_TYPES)
                               and method.name == "__init__")
            for function in choices:
                try:
                    signature = python_source_signature(ast.unparse(function), function.name)
                    parent = _parent_binding(function, owner, classes) if owner is not None else None
                except (ValueError, SyntaxError, RecursionError):
                    continue
                yield path, function.lineno, signature, skip, parent

    return list(inspect(tree.body))


def _reexports(module, path, member, text):
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    package = module.split("/") if "/__init__." in path else module.split("/")[:-1]
    results = []
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom) or not node.level or node.level > len(package):
            continue
        if node.module is None:
            continue
        root = [*package[:len(package) - node.level + 1], *node.module.split(".")]
        results.extend(("/".join(root), alias.name) for alias in node.names
                       if alias.name != "*" and (alias.asname or alias.name) == member)
    return results


def _declarations(module, member, tracked, read, seen=frozenset()):
    key = (module, member)
    if key in seen or len(seen) >= 4:
        return []
    roots = []
    for prefix in ("", "src/"):
        roots.extend((f"{prefix}{module}/__init__.pyi", f"{prefix}{module}.pyi",
                      f"{prefix}{module}/__init__.py", f"{prefix}{module}.py"))
        roots.append(f"{prefix}{module}-stubs/__init__.pyi")
    declarations = []
    for name in roots:
        if name not in tracked:
            continue
        source = "".join(read("head", name))
        direct = _signatures(name, source, member)
        declarations.extend(direct)
        if not direct:
            for package, original in _reexports(module, name, member, source):
                declarations.extend(_declarations(package, original, tracked, read, seen | {key}))
    return declarations


def check_examples(findings, tracked, read):
    """Return only call shapes that every available pinned public declaration rejects."""
    results = []
    cached = {}
    seen = set()
    for finding in findings[:8]:
        for fragment in _CODE.findall(finding["trigger"])[:10]:
            try:
                tree = ast.parse(fragment, mode="exec")
            except (SyntaxError, ValueError, RecursionError):
                continue
            for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
                if any(isinstance(argument, ast.Starred) for argument in call.args):
                    continue
                keywords = tuple(keyword.arg for keyword in call.keywords)
                if None in keywords or len(keywords) != len(set(keywords)):
                    continue
                names = _qualified(call.func)
                if not names or len(names) > 4:
                    continue
                module, member = "/".join(names[:-1]), names[-1]
                if (module, member) not in cached:
                    cached[module, member] = _declarations(module, member, tracked, read)
                options = cached[module, member]
                if not options:
                    continue
                call_text = ast.unparse(call)
                identity = finding["key"], call_text
                if identity in seen:
                    continue
                seen.add(identity)
                failures = []
                for file, line, signature, receiver, parent in options:
                    shape = PythonCallShape(id=finding["key"], title=call_text, keywords=keywords,
                                            positional_count=len(call.args) + receiver)
                    accepted, reason = _bind(signature, shape)
                    residual = tuple(name for name in keywords if name not in signature.parameters)
                    if accepted and parent is not None and residual:
                        parent_signature, line, positional, forwarded = parent
                        if set(forwarded) & set(residual):
                            accepted, reason = False, "Forwarded call supplies a keyword twice."
                        else:
                            parent_shape = PythonCallShape(id=finding["key"], title=call_text,
                                                           positional_count=positional,
                                                           keywords=(*forwarded, *residual))
                            accepted, reason = _bind(parent_signature, parent_shape)
                    if accepted:
                        break
                    failures.append({"file":file, "line":line, "reason":reason})
                else:
                    results.append({"finding":finding["key"], "example":call_text,
                                    "status":"does_not_bind", "declarations":failures[:4]})
                if len(results) == 8:
                    return results
    return results
