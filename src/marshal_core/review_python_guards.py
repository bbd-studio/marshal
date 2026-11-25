"""Suggest bounded input combinations for Python guards and local assignments."""

import ast
from collections import Counter, defaultdict
from copy import copy
from itertools import islice, product
from math import isfinite, prod
import operator

from marshal_core.review_python_boundaries import (
    _NESTED_SCOPES,
    _defined_names,
    _field_bindings,
    _find_function,
    _nodes,
    _number,
    _parse,
)
from marshal_core.review_test_inputs import _index_domain, _validate_bounds, _value_key

_COMPARISONS = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne,
    ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.In: lambda member, collection: member in collection,
    ast.NotIn: lambda member, collection: member not in collection,
}
_IDENTITY = {ast.Is: operator.is_, ast.IsNot: operator.is_not}
_TYPES = {"str": str, "bool": bool, "int": int, "float": float, "dict": dict, "list": list}
_ARITHMETIC = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
}
_EXTREMA = {"min": min, "max": max}
_MAX_ALIAS_NODES = 128
_MUTATING_METHODS = {
    "add", "append", "clear", "difference_update", "discard", "extend", "insert", "intersection_update",
    "pop", "popitem", "remove", "reverse", "setdefault", "sort", "symmetric_difference_update", "update",
}


def _bounded_power(base, exponent):
    if abs(exponent) > 16 or (type(base) is int and base.bit_length() > 256):
        raise ValueError("power exceeds the numeric planning bounds")
    return base ** exponent


def _guard_bodies(source, function):
    guards = defaultdict(list)
    for node in _nodes(_find_function(_parse(source), function).body):
        if isinstance(node, ast.If):
            guards[tuple(ast.dump(statement) for statement in node.body)].append(node.test)
    return guards


def _if_sites(body, aliases, names, bindings, *, stop_at_exit=False):
    aliases = aliases.copy()
    for node in body:
        if stop_at_exit and isinstance(node, (ast.Return, ast.Raise)):
            break
        if isinstance(node, ast.If):
            yield node, _resolve_aliases(node.test, aliases, bindings), aliases
        if names:
            _update_aliases(node, aliases, names, bindings)


def _guard_alias_names(target, bindings):
    if not bindings:
        return ()
    return _alias_names(target.body, bindings.keys() - _parameters(target))


def _guard_paths(source, function, bindings=()):
    guards = defaultdict(list)
    target = _find_function(_parse(source), function)
    names = _guard_alias_names(target, bindings)

    def visit(body, enclosing, aliases):
        for node, test, current in _if_sites(body, aliases, names, bindings):
            identity = tuple(ast.dump(statement) for statement in node.body)
            taken = (*enclosing, test)
            effective = ast.BoolOp(op=ast.And(), values=list(taken)) if enclosing else test
            guards[identity].append(effective)
            visit(node.body, taken, current)
            visit(node.orelse, (*enclosing, ast.UnaryOp(op=ast.Not(), operand=test)), current)

    visit(target.body, (), {})
    return guards


def _branch_effects(source, function):
    branches = defaultdict(list)

    def visit(body, enclosing):
        for node in body:
            if not isinstance(node, ast.If):
                continue
            for statements, test in (
                (node.body, node.test),
                (node.orelse, ast.UnaryOp(op=ast.Not(), operand=node.test)),
            ):
                if not statements:
                    continue
                path = (*enclosing, test)
                key = tuple(ast.dump(term) for term in path)
                direct = tuple(ast.dump(stmt) for stmt in statements if not isinstance(stmt, ast.If))
                effective = ast.BoolOp(op=ast.And(), values=list(path)) if enclosing else test
                branches[key].append((direct, effective))
                visit(statements, path)

    visit(_find_function(_parse(source), function).body, ())
    return branches


def _exit_guard_sites(source, function, bindings=()):
    sites = defaultdict(list)
    target = _find_function(_parse(source), function)
    names = _guard_alias_names(target, bindings)

    def visit(body, enclosing, original, earlier, aliases):
        prior_tests = list(earlier)
        for node, test, current in _if_sites(body, aliases, names, bindings, stop_at_exit=True):
            key = (*original, ast.dump(node.test))
            opposite = ast.UnaryOp(op=ast.Not(), operand=test)
            exits = isinstance(node.body[-1], (ast.Return, ast.Raise))
            sites[key].append((enclosing, tuple(prior_tests), test, exits))
            visit(node.body, (*enclosing, test), key, prior_tests, current)
            other_key = (*original, ast.dump(ast.UnaryOp(op=ast.Not(), operand=node.test)))
            visit(node.orelse, (*enclosing, opposite), other_key, prior_tests, current)
            if exits:
                prior_tests.append(test)
            if node.orelse and isinstance(node.orelse[-1], (ast.Return, ast.Raise)):
                prior_tests.append(opposite)

    visit(target.body, (), (), (), {})
    return sites


def _assignment_values(source, function):
    assignments = defaultdict(list)
    for node in _find_function(_parse(source), function).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target = node.target
        else:
            continue
        if isinstance(target, ast.Name):
            assignments[target.id].append(node.value)
    return assignments


def _local_assignment(statement):
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target = statement.targets[0]
    elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
        target = statement.target
    else:
        return None
    if isinstance(target, ast.Name):
        return target.id, statement.value
    return None


def _alias_branches(statement):
    if not isinstance(statement, ast.If) or any(
        isinstance(node, (ast.Return, ast.Raise, ast.Break, ast.Continue))
        for node in _nodes((*statement.body, *statement.orelse))
    ):
        return None
    return statement.body, statement.orelse


def _alias_writes(body):
    for statement in body:
        assignment = _local_assignment(statement)
        if assignment:
            yield assignment[0]
        elif branches := _alias_branches(statement):
            for branch in branches:
                yield from _alias_writes(branch)


def _mutation_owner(node):
    if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(node.ctx, (ast.Store, ast.Del)):
        owner = node.value
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _MUTATING_METHODS:
        owner = node.func.value
    else:
        return None
    while isinstance(owner, (ast.Attribute, ast.Subscript)):
        owner = owner.value
    return owner.id if isinstance(owner, ast.Name) else None


def _alias_names(body, bindings):
    nodes = [node for statement in body for node in ast.walk(statement)]
    writes = Counter(node.id for node in nodes if isinstance(node, ast.Name)
                     and isinstance(node.ctx, (ast.Store, ast.Del)))
    excluded = set()
    for node in nodes:
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            excluded.update(node.names)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            excluded.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                               ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            excluded.add(node.name)
        elif isinstance(node, ast.MatchMapping):
            excluded.add(node.rest)
        elif (owner := _mutation_owner(node)) is not None:
            excluded.add(owner)
    return {name for name, count in Counter(_alias_writes(body)).items()
            if writes[name] == count and name not in excluded and name not in bindings}


class _AliasExpansion(ast.NodeTransformer):
    def __init__(self, aliases, bindings):
        self.aliases = aliases
        self.bindings = bindings
        self.remaining = _MAX_ALIAS_NODES

    def visit(self, node):
        self.remaining -= 1
        if self.remaining < 0:
            raise ValueError("call argument expansion exceeded its node limit")
        if isinstance(node, _NESTED_SCOPES):
            return node
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if (value := self.aliases.get(node.id)) is not None:
                self.remaining -= sum(1 for _ in islice(ast.walk(value), self.remaining + 1)) - 1
                if self.remaining < 0:
                    raise ValueError("call argument expansion exceeded its node limit")
                return value
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.Call)) and ast.unparse(node) in self.bindings:
            return node
        return super().visit(node)

    def generic_visit(self, node):
        result = copy(node)
        for name, value in ast.iter_fields(node):
            if isinstance(value, ast.AST):
                setattr(result, name, self.visit(value))
            elif isinstance(value, list):
                setattr(result, name, [self.visit(item) if isinstance(item, ast.AST) else item for item in value])
        return result


def _resolve_aliases(value, aliases, bindings):
    if not aliases:
        return value
    try:
        return _AliasExpansion(aliases, bindings).visit(value)
    except ValueError:
        return value


def _update_aliases(statement, aliases, names, bindings):
    if assignment := _local_assignment(statement):
        name, value = assignment
        if name in names:
            aliases[name] = _resolve_aliases(value, aliases, bindings)
        return
    if not (branches := _alias_branches(statement)):
        return
    paths = [aliases.copy(), aliases.copy()]
    for body, path in zip(branches, paths, strict=True):
        for item in body:
            _update_aliases(item, path, names, bindings)
    test = _resolve_aliases(statement.test, aliases, bindings)
    yes, no = paths
    for name in dict.fromkeys((*yes, *no)):
        taken, skipped = yes.get(name), no.get(name)
        if taken is skipped:
            if taken is not aliases.get(name):
                aliases[name] = taken
            continue
        value = None
        if taken is not None and skipped is not None:
            merged = ast.IfExp(test=test, body=taken, orelse=skipped)
            if sum(1 for _ in islice(ast.walk(merged), _MAX_ALIAS_NODES + 1)) <= _MAX_ALIAS_NODES:
                value = merged
        aliases[name] = value


def _call_site_nodes(statements):
    for node in statements:
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # Python evaluates the first iterable in the surrounding scope.
            yield from _call_site_nodes((node.generators[0].iter,))
        elif not isinstance(node, _NESTED_SCOPES):
            yield node
            yield from _call_site_nodes(ast.iter_child_nodes(node))


def _calls_with_aliases(body, bindings):
    names = _alias_names(body, bindings)
    aliases = {}
    for statement in body:
        for node in _call_site_nodes((statement,)):
            if isinstance(node, ast.Call):
                yield node, aliases
        if names:
            _update_aliases(statement, aliases, names, bindings)


def _call_arguments(source, function, signatures, bindings):
    body = _find_function(_parse(source), function).body
    for node, aliases in _calls_with_aliases(body, bindings):
        if any(isinstance(arg, ast.Starred) for arg in node.args) or any(
            item.arg is None for item in node.keywords
        ):
            continue
        keywords = sorted(((item.arg, item.value) for item in node.keywords), key=lambda item: item[0])
        if len({key for key, _ in keywords}) != len(keywords):
            continue
        callee = ast.unparse(node.func)
        if callee in signatures:
            names = signatures[callee]
            if len(node.args) > len(names):
                continue
            supplied = list(zip(names, node.args)) + keywords
            by_name = dict(supplied)
            if len(by_name) != len(supplied) or by_name.keys() - set(names):
                continue
            operands = [(name, by_name[name]) for name in names if name in by_name]
        else:
            operands = list(enumerate(node.args)) + keywords
        resolved = [_resolve_aliases(term, aliases, bindings) for _, term in operands]
        yield callee, operands, resolved


def _call_argument_values(calls, *, resolved=False):
    arguments = defaultdict(list)
    for callee, operands, aliases in calls:
        for index, (slot, value) in enumerate(operands):
            neighbors = tuple((key, ast.dump(term)) for key, term in operands if key != slot)
            arguments[(callee, slot, neighbors)].append(aliases[index] if resolved else value)
    return arguments


def _call_vectors(calls, *, resolved=False):
    by_slots = defaultdict(list)
    for callee, operands, aliases in calls:
        identity = callee, tuple(slot for slot, _ in operands)
        by_slots[identity].append(aliases if resolved else [value for _, value in operands])
    return by_slots


def _call_signatures(signatures):
    if signatures is None:
        return {}
    if not isinstance(signatures, dict):
        raise ValueError("call signatures must map callees to positional parameter names")
    for name, parameters in signatures.items():
        if (
            not isinstance(name, str) or not all(part.isidentifier() for part in name.split("."))
            or not isinstance(parameters, list)
            or not all(isinstance(param, str) and param.isidentifier() for param in parameters)
            or len(parameters) != len(set(parameters))
        ):
            raise ValueError("each signature requires a dotted callee and distinct parameter names")
    return signatures


def _vector_input_changes(base, head, values, expressions, old_shadowed, new_shadowed):
    witnesses = []
    for identity, after_calls in head.items():
        if len(after_calls) != 1 or len(base.get(identity, ())) != 1:
            continue
        changes = [(a, b) for a, b in zip(base[identity][0], after_calls[0], strict=True)
                   if ast.dump(a) != ast.dump(b)]
        if len(changes) < 2:
            continue
        terms = [
            (_assignment_expression(a, expressions, old_shadowed),
             _assignment_expression(b, expressions, new_shadowed))
            for a, b in changes
        ]
        if any(left is None or right is None for left, right in terms):
            continue
        used = set().union(*(left[0] | right[0] for left, right in terms))
        fields_used = [field for field in values if field in used]
        if not fields_used:
            continue
        nearest = {}
        for distance, row in _candidate_rows(values, fields_used):
            try:
                differs = tuple(i for i, (a, b) in enumerate(terms)
                                if _value_key(a[1](row)) != _value_key(b[1](row)))
            except (TypeError, ValueError, AttributeError, ArithmeticError):
                continue
            if differs and (differs not in nearest or distance < nearest[differs][0]):
                nearest[differs] = (distance, row)
        witnesses.extend((len(slots), distance, row) for slots, (distance, row) in nearest.items())
    return [row for _, _, row in sorted(witnesses, key=lambda item: (-item[0], item[1]))]


def _literal(node):
    return isinstance(node, ast.Constant) and (
        node.value is None or type(node.value) in (bool, str)
    )


def _operand(node, expressions):
    names = expressions.get(ast.unparse(node), ())
    if len(names) == 1:
        field = names[0]
        return {field}, operator.itemgetter(field)
    if isinstance(node, ast.Subscript):
        index = node.slice.value if isinstance(node.slice, ast.Constant) else _number(node.slice)
        if type(index) in (int, str):
            container = _operand(node.value, expressions)
            if container is not None:
                return container[0], lambda row: _indexed_value(container[1](row), index)
    if _literal(node):
        return set(), lambda _: node.value
    if (number := _number(node)) is not None:
        return set(), lambda _: number
    if isinstance(node, (ast.List, ast.Tuple)) and all(
        _literal(value) or _number(value) is not None for value in node.elts
    ):
        values = ast.literal_eval(node)
        return set(), lambda _: values
    return None


def _indexed_value(container, index):
    if isinstance(index, str):
        if type(container) is not dict or index not in container:
            raise ValueError("expected a present key in a finite mapping")
        return container[index]
    if type(container) not in (list, tuple, str) or not -len(container) <= index < len(container):
        raise ValueError("expected an in-range index into a finite sequence")
    return container[index]


def _short_circuit(row, operands, stop_on_truthy):
    for evaluate in operands[:-1]:
        value = evaluate(row)
        if bool(value) == stop_on_truthy:
            return value
    return operands[-1](row)


def _finite_numeric(value):
    if type(value) not in (int, float) or (type(value) is float and not isfinite(value)):
        raise TypeError("numeric planning requires a finite integer or decimal")
    return value


def _arithmetic_operation(node, shadowed):
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
        return _bounded_power, (node.left, node.right)
    if isinstance(node, ast.BinOp) and type(node.op) in _ARITHMETIC:
        return _ARITHMETIC[type(node.op)], (node.left, node.right)
    if (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in _EXTREMA and node.func.id not in shadowed
        and len(node.args) >= 2 and not node.keywords
    ):
        return _EXTREMA[node.func.id], node.args
    return None


def _numeric_expression(node, expressions, shadowed):
    if isinstance(node, ast.IfExp):
        condition = _expression(node.test, expressions, shadowed)
        left = _numeric_expression(node.body, expressions, shadowed)
        right = _numeric_expression(node.orelse, expressions, shadowed)
        if condition is None or left is None or right is None:
            return None
        return (
            condition[0] | left[0] | right[0],
            lambda row: left[1](row) if condition[1](row) else right[1](row),
        )
    operation = _arithmetic_operation(node, shadowed)
    if operation is None:
        operand = _operand(node, expressions)
        if operand is None:
            return None
        return operand[0], lambda row: _finite_numeric(operand[1](row))
    apply, children = operation
    terms = [_numeric_expression(child, expressions, shadowed) for child in children]
    if any(term is None for term in terms):
        return None
    fields = set().union(*(term[0] for term in terms))
    return fields, lambda row: _finite_numeric(apply(*(term[1](row) for term in terms)))


def _assignment_expression(node, expressions, shadowed):
    if _arithmetic_operation(node, shadowed) is not None:
        return _numeric_expression(node, expressions, shadowed)
    expression = _expression(node, expressions, shadowed)
    if expression is None and isinstance(node, ast.IfExp):
        return _numeric_expression(node, expressions, shadowed)
    return expression


def _parameters(target):
    arguments = target.args
    parameters = {arg.arg for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)}
    parameters.update(arg.arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None)
    return parameters


def _assignment_shadowed(source, function):
    module = _parse(source)
    target = _find_function(module, function)
    return _parameters(target) | _defined_names(module.body) | _defined_names(target.body)


def _filtered_sequence(node, expressions, shadowed):
    if len(node.generators) != 1:
        return None
    generator, = node.generators
    if (generator.is_async or not isinstance(generator.target, ast.Name)
            or not isinstance(node.elt, ast.Name) or node.elt.id != generator.target.id or not generator.ifs):
        return None
    source = _expression(generator.iter, expressions, shadowed)
    if source is None:
        return None
    name = generator.target.id
    element = object()
    scope = {term: fields for term, fields in expressions.items()
             if term != name and not term.startswith((name + ".", name + "["))}
    scope[name] = [element]
    filters = [_expression(test, scope, shadowed | {name}) for test in generator.ifs]
    if any(test is None for test in filters):
        return None
    fields = source[0].union(*(test[0] for test in filters)) - {element}

    def evaluate(row):
        values = source[1](row)
        if type(values) not in (list, tuple) or len(values) > 4096:
            raise ValueError("expected a bounded sequence for a filter")
        scope = row.copy()
        result = []
        for value in values:
            scope[element] = value
            if all(test(scope) for _, test in filters):
                result.append(value)
        return result

    return fields, evaluate


def _expression(node, expressions, shadowed=frozenset()):
    if isinstance(node, ast.ListComp):
        return _filtered_sequence(node, expressions, shadowed)
    if isinstance(node, ast.JoinedStr):
        terms = []
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                if part.format_spec is not None or part.conversion != -1:
                    return None
                part = part.value
            term = _operand(part, expressions)
            if term is None:
                return None
            terms.append(term)
        return (
            set().union(*(term[0] for term in terms)),
            lambda row: "".join(str(term[1](row)) for term in terms),
        )
    if isinstance(node, ast.Call) and not node.keywords:
        if (isinstance(node.func, ast.Name) and node.func.id in {"bool", "len"}
                and node.func.id not in shadowed and len(node.args) == 1):
            value = _expression(node.args[0], expressions, shadowed)
            if value is not None:
                operation = bool if node.func.id == "bool" else len
                return value[0], lambda row: operation(value[1](row))
        if (isinstance(node.func, ast.Name) and node.func.id == "isinstance"
                and len(node.args) == 2 and isinstance(node.args[1], ast.Name)
                and node.args[1].id in _TYPES):
            value = _operand(node.args[0], expressions)
            expected = _TYPES[node.args[1].id]
            if value is not None:
                return value[0], lambda row: isinstance(value[1](row), expected)
        if (isinstance(node.func, ast.Attribute) and node.func.attr in {"endswith", "find", "startswith"}
                and len(node.args) == 1):
            value = _operand(node.func.value, expressions)
            part = _expression(node.args[0], expressions, shadowed)
            if value is not None and part is not None:
                method = getattr(str, node.func.attr)
                return value[0] | part[0], lambda row: method(value[1](row), part[1](row))
    if isinstance(node, ast.IfExp):
        condition = _expression(node.test, expressions, shadowed)
        body = _expression(node.body, expressions, shadowed)
        otherwise = _expression(node.orelse, expressions, shadowed)
        if condition is None or body is None or otherwise is None:
            return None
        return (
            condition[0] | body[0] | otherwise[0],
            lambda row: body[1](row) if condition[1](row) else otherwise[1](row),
        )
    if isinstance(node, ast.BoolOp):
        terms = [_expression(value, expressions, shadowed) for value in node.values]
        if any(term is None for term in terms):
            return None
        fields, evaluate = zip(*terms)
        stop_on_truthy = isinstance(node.op, ast.Or)
        return set().union(*fields), lambda row: _short_circuit(row, evaluate, stop_on_truthy)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        child = _expression(node.operand, expressions, shadowed)
        if child is not None:
            fields, evaluate = child
            return fields, lambda row: not evaluate(row)
        return None
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, right = node.left, node.comparators[0]
        operation = type(node.ops[0])
        compare = _COMPARISONS.get(operation)
        if compare is None and any(
            _literal(item) and type(item.value) is not str for item in (left, right)
        ):
            compare = _IDENTITY.get(operation)
        a, b = _expression(left, expressions, shadowed), _expression(right, expressions, shadowed)
        if compare is not None and a is not None and b is not None:
            return a[0] | b[0], lambda row: compare(a[1](row), b[1](row))
        return None
    return _operand(node, expressions)


def _changed_inputs(
    base_source,
    head_source,
    function,
    fields,
    domain,
    *,
    collect,
    guard,
    max_combinations,
):
    values, expressions = _planning_domain(
        fields, domain, max_combinations, allow_calls=collect is _guard_paths,
    )

    base = collect(base_source, function)
    head = collect(head_source, function)
    base_shadowed = _assignment_shadowed(base_source, function)
    head_shadowed = _assignment_shadowed(head_source, function)
    inputs = _matched_input_changes(base, head, values, expressions, base_shadowed, head_shadowed, guard=guard)
    if collect is not _guard_paths:
        return inputs
    resolved = _matched_input_changes(
        collect(base_source, function, expressions), collect(head_source, function, expressions),
        values, expressions, base_shadowed, head_shadowed, guard=guard,
    )
    return list({_value_key(row): row for row in inputs + resolved}.values())


def _matched_input_changes(base, head, values, expressions, base_shadowed, head_shadowed, *, guard):
    targets = {}
    for identity, after_nodes in head.items():
        before_nodes = base.get(identity, ())
        if len(before_nodes) != 1 or len(after_nodes) != 1:
            continue
        before, after = before_nodes[0], after_nodes[0]
        if ast.dump(before) == ast.dump(after):
            continue
        if guard:
            a = _expression(before, expressions, base_shadowed)
            b = _expression(after, expressions, head_shadowed)
        else:
            a = _assignment_expression(before, expressions, base_shadowed)
            b = _assignment_expression(after, expressions, head_shadowed)
        if a is None or b is None:
            continue
        used = a[0] | b[0]
        selected = [field for field in values if field in used]
        if not selected:
            continue
        closest = {}
        for distance, row in _candidate_rows(values, selected):
            try:
                left, right = a[1](row), b[1](row)
            except (TypeError, ValueError, AttributeError, ArithmeticError):
                continue
            if guard:
                outcome = bool(left), bool(right)
                if outcome[0] == outcome[1]:
                    continue
            else:
                if _value_key(left) == _value_key(right):
                    continue
                outcome = None
            if outcome not in closest or distance < closest[outcome][0]:
                closest[outcome] = distance, row
        for _, row in closest.values():
            targets.setdefault(_value_key(row), row)
    return list(targets.values())


def _planning_domain(fields, domain, max_combinations, *, allow_calls, allow_recorded_calls=False):
    _validate_bounds(domain, 1, max_combinations)
    values, _ = _index_domain(domain)
    if prod(map(len, values.values())) > max_combinations:
        raise ValueError(f"test input domain exceeds max_combinations ({max_combinations})")
    expressions, _, _ = _field_bindings(
        fields, allow_zero_arg_calls=allow_calls, allow_recorded_calls=allow_recorded_calls,
    )
    if unknown := fields.keys() - domain.keys():
        raise ValueError(f"input bindings reference unknown fields {sorted(unknown)!r}")
    return values, expressions


def _candidate_rows(values, selected):
    for indices in product(*(range(len(values[field])) for field in selected)):
        row = {field: values[field][index] for field, index in zip(selected, indices)}
        yield sum(index != 0 for index in indices), row


def python_guard_inputs(
    base_source: str,
    head_source: str,
    function: str,
    fields: dict[str, str],
    domain: dict[str, list[object]],
    *,
    max_combinations: int = 4096,
) -> list[dict[str, object]]:
    """Select a nearby witness in each direction for matched if-guard changes."""
    return _changed_inputs(
        base_source,
        head_source,
        function,
        fields,
        domain,
        collect=_guard_bodies,
        guard=True,
        max_combinations=max_combinations,
    )


def python_guard_path_inputs(
    base_source: str,
    head_source: str,
    function: str,
    fields: dict[str, str],
    domain: dict[str, list[object]],
    *,
    max_combinations: int = 4096,
) -> list[dict[str, object]]:
    """Select inputs for changes under nested, bound if/else conditions."""
    return _changed_inputs(
        base_source, head_source, function, fields, domain,
        collect=_guard_paths, guard=True, max_combinations=max_combinations,
    )


def python_changed_branch_inputs(
    base_source: str,
    head_source: str,
    function: str,
    fields: dict[str, str],
    domain: dict[str, list[object]],
    *,
    max_combinations: int = 4096,
) -> list[dict[str, object]]:
    """Select inputs satisfying stable branch conditions around changed statements."""
    values, expressions = _planning_domain(fields, domain, max_combinations, allow_calls=True)
    prior = _branch_effects(base_source, function)
    updated = _branch_effects(head_source, function)
    results = {}
    for path, branches in updated.items():
        if len(branches) != 1 or len(prior.get(path, ())) != 1:
            continue
        (body, guard), = branches
        if body == prior[path][0][0]:
            continue
        expression = _expression(guard, expressions)
        if expression is None or not expression[0]:
            continue
        selected = [field for field in values if field in expression[0]]
        closest = None
        for distance, row in _candidate_rows(values, selected):
            if closest is not None and distance >= closest[0]:
                continue
            try:
                applies = bool(expression[1](row))
            except (TypeError, ValueError, AttributeError):
                continue
            if applies:
                closest = distance, row
        if closest is not None:
            results.setdefault(_value_key(closest[1]), closest[1])
    return list(results.values())


def python_new_guard_pairs(
    base_source: str,
    head_source: str,
    function: str,
    fields: dict[str, str],
    domain: dict[str, list[object]],
    *,
    max_combinations: int = 4096,
) -> list[dict]:
    """Pair a new exit with a nearby bypass under matching enclosing conditions."""
    values, expressions = _planning_domain(fields, domain, max_combinations, allow_calls=True)
    prior = _exit_guard_sites(base_source, function)
    updated = _exit_guard_sites(head_source, function)
    resolved = _exit_guard_sites(head_source, function, expressions)
    shadowed = _assignment_shadowed(head_source, function)
    pairs = []
    seen = set()
    for key, sites in updated.items():
        if key in prior or len(sites) != 1:
            continue
        (path, earlier, node, exits), = sites
        (resolved_path, resolved_earlier, resolved_test, _), = resolved[key]
        guard = _expression(resolved_test, expressions, shadowed)
        enclosing = [_expression(test, expressions, shadowed) for test in resolved_path]
        if guard is None or any(term is None for term in enclosing):
            guard = _expression(node, expressions, shadowed)
            enclosing = [_expression(test, expressions, shadowed) for test in path]
        if not exits or guard is None or not guard[0] or any(term is None for term in enclosing):
            continue
        previous = [
            term for raw, current in zip(earlier, resolved_earlier, strict=True)
            if (term := _expression(current, expressions, shadowed) or _expression(raw, expressions, shadowed))
            is not None
        ]
        used = guard[0].union(*(term[0] for term in enclosing + previous))
        selected = [field for field in values if field in used]
        taken, bypassed = [], []
        for distance, row in _candidate_rows(values, selected):
            try:
                if not all(term[1](row) for term in enclosing) or any(term[1](row) for term in previous):
                    continue
                group = taken if guard[1](row) else bypassed
                group.append((distance, row))
            except (TypeError, ValueError, AttributeError):
                continue
        if not taken or not bypassed:
            continue
        _, candidate = min(taken, key=lambda item: item[0])
        candidate_keys = {field: _value_key(value) for field, value in candidate.items()}

        def distance_to_candidate(item):
            distance, row = item
            changes = sum(_value_key(row[field]) != candidate_keys[field] for field in selected)
            return changes, distance

        _, reference = min(bypassed, key=distance_to_candidate)
        pair = {"reference": reference, "candidate": candidate}
        identity = _value_key(pair)
        if identity not in seen:
            pairs.append({"guard": ast.unparse(node), **pair})
            seen.add(identity)
    return pairs


def python_assignment_inputs(
    base_source: str,
    head_source: str,
    function: str,
    fields: dict[str, str],
    domain: dict[str, list[object]],
    *,
    max_combinations: int = 4096,
) -> list[dict[str, object]]:
    """Select a nearby witness per changed assignment to a unique local name."""
    return _changed_inputs(
        base_source,
        head_source,
        function,
        fields,
        domain,
        collect=_assignment_values,
        guard=False,
        max_combinations=max_combinations,
    )


def _return_sites(source, function, bindings):
    target = _find_function(_parse(source), function)
    names = _guard_alias_names(target, bindings)
    sites = defaultdict(list)

    def visit(body, path, conditions, aliases):
        aliases = aliases.copy()
        for statement in body:
            if isinstance(statement, ast.Return):
                value = _resolve_aliases(statement.value or ast.Constant(value=None), aliases, bindings)
                sites[path].append((conditions, value))
                return False
            if isinstance(statement, ast.Raise):
                return False
            if isinstance(statement, ast.If):
                test = _resolve_aliases(statement.test, aliases, bindings)
                negate = ast.UnaryOp(op=ast.Not(), operand=test)
                identity = ast.dump(statement.test)
                taken = visit(statement.body, (*path, (identity, True)), (*conditions, test), aliases)
                skipped = visit(statement.orelse, (*path, (identity, False)), (*conditions, negate), aliases)
                if not taken and not skipped:
                    return False
                if not taken or not skipped:
                    conditions = (*conditions, negate if not taken else test)
            elif any(isinstance(node, (ast.Return, ast.Raise)) for node in _nodes((statement,))):
                # An unsupported compound statement may intercept the return path.
                return False
            if names:
                _update_aliases(statement, aliases, names, bindings)
        return True

    visit(target.body, (), (), {})
    return sites


def _return_expression(node, expressions, shadowed):
    if isinstance(node, (ast.Tuple, ast.List)) and node.elts:
        terms = [_return_expression(item, expressions, shadowed) for item in node.elts]
        if any(term is None for term in terms):
            return None
        constructor = tuple if isinstance(node, ast.Tuple) else list
        return set().union(*(term[0] for term in terms)), lambda row: constructor(term[1](row) for term in terms)
    return _assignment_expression(node, expressions, shadowed)


def _same_return(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(_same_return(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_return(value, right[key]) for key, value in left.items())
    return left == right


def python_return_inputs(
    base_source: str,
    head_source: str,
    function: str,
    fields: dict[str, str],
    domain: dict[str, list[object]],
    *,
    max_combinations: int = 4096,
) -> list[dict[str, object]]:
    """Select declared inputs that can reach differing returns on both revisions."""
    values, expressions = _planning_domain(
        fields, domain, max_combinations, allow_calls=True, allow_recorded_calls=True,
    )
    base = _return_sites(base_source, function, expressions)
    head = _return_sites(head_source, function, expressions)
    old_shadowed, new_shadowed = (_assignment_shadowed(text, function) for text in (base_source, head_source))
    cases = {}
    for path, after in head.items():
        before = base.get(path, ())
        if len(before) != 1 or len(after) != 1:
            continue
        (old_path, old_value), = before
        (new_path, new_value), = after
        if ast.dump(old_value) == ast.dump(new_value):
            continue
        checks = [_expression(node, expressions, old_shadowed) for node in old_path]
        checks.extend(_expression(node, expressions, new_shadowed) for node in new_path)
        old = _return_expression(old_value, expressions, old_shadowed)
        new = _return_expression(new_value, expressions, new_shadowed)
        if old is None or new is None or any(check is None for check in checks):
            continue
        used = old[0].union(new[0], *(check[0] for check in checks))
        selected = [field for field in values if field in used] or list(values)
        witness = None
        for distance, row in _candidate_rows(values, selected):
            if witness is not None and distance >= witness[0]:
                continue
            try:
                if all(check[1](row) for check in checks) and not _same_return(old[1](row), new[1](row)):
                    witness = distance, row
            except (TypeError, ValueError, AttributeError, ArithmeticError):
                continue
        if witness is not None:
            cases.setdefault(_value_key(witness[1]), witness[1])
    return list(cases.values())


def _mapping_access_sites(source, function):
    sites = defaultdict(list)
    for node in _nodes(_find_function(_parse(source), function).body):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            owner, key, operation, required = node.value, node.slice, "read", True
        elif (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"get", "pop"} and len(node.args) in (1, 2)
            and not node.keywords and not any(isinstance(arg, ast.Starred) for arg in node.args)
        ):
            owner, key = node.func.value, node.args[0]
            operation = "pop" if node.func.attr == "pop" else "read"
            required = operation == "pop" and len(node.args) == 1
        else:
            continue
        sites[(ast.unparse(owner), ast.unparse(key), operation)].append((key, required))
    return sites


def python_mapping_access_inputs(
    base_source: str,
    head_source: str,
    function: str,
    fields: dict[str, str],
    domain: dict[str, list[object]],
    *,
    max_combinations: int = 4096,
) -> list[dict[str, object]]:
    """Choose missing-key inputs where a matched dict access changes its requirement."""
    values, expressions = _planning_domain(fields, domain, max_combinations, allow_calls=False)
    base = _mapping_access_sites(base_source, function)
    head = _mapping_access_sites(head_source, function)
    witnesses = {}
    for identity, after in head.items():
        before = base.get(identity, ())
        if len(before) != 1 or len(after) != 1 or before[0][1] == after[0][1]:
            continue
        owner_fields = expressions.get(identity[0], ())
        key = _operand(after[0][0], expressions)
        if len(owner_fields) != 1 or key is None:
            continue
        owner, = owner_fields
        related = {owner} | key[0]
        selected = [field for field in values if field in related]
        closest_distance = len(selected) + 1
        witness = None
        for distance, row in _candidate_rows(values, selected):
            if distance >= closest_distance or type(row[owner]) is not dict:
                continue
            try:
                item = key[1](row)
            except (TypeError, ValueError, AttributeError, ArithmeticError):
                continue
            if isinstance(item, str) and item not in row[owner]:
                witness = row
                closest_distance = distance
        if witness is not None:
            witnesses.setdefault(_value_key(witness), witness)
    return list(witnesses.values())


def python_call_argument_inputs(
    base_source: str,
    head_source: str,
    function: str,
    fields: dict[str, str],
    domain: dict[str, list[object]],
    *,
    max_combinations: int = 4096,
    signatures: dict[str, list[str]] | None = None,
) -> list[dict[str, object]]:
    """Find nearby inputs that change the actual argument values of matched calls."""
    signatures = _call_signatures(signatures)
    values, expressions = _planning_domain(fields, domain, max_combinations, allow_calls=False)
    base, head = (list(_call_arguments(source, function, signatures, expressions))
                  for source in (base_source, head_source))
    old_shadowed, new_shadowed = (_assignment_shadowed(source, function) for source in (base_source, head_source))
    witnesses = {}
    for resolved in (False, True):
        vectors = _vector_input_changes(
            _call_vectors(base, resolved=resolved), _call_vectors(head, resolved=resolved),
            values, expressions, old_shadowed, new_shadowed,
        )
        single = _matched_input_changes(
            _call_argument_values(base, resolved=resolved), _call_argument_values(head, resolved=resolved),
            values, expressions, old_shadowed, new_shadowed, guard=False,
        )
        witnesses.update((_value_key(row), row) for row in vectors + single)
    return list(witnesses.values())
