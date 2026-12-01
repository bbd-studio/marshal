"""Retrieve pinned async producer and consumer code for functional review."""

from collections import deque
from functools import lru_cache
import json
from pathlib import PurePosixPath
import re

from marshal_core.review_js_dependencies import _text, _tree
from marshal_core.review_patch_units import file_sections, patch_file_paths, review_input


_EXTENSIONS = {".js", ".jsx", ".cjs", ".mjs", ".ts", ".tsx", ".mts", ".cts"}
_DECLARATIONS = {"function_declaration", "method_definition", "variable_declarator"}
_FUNCTIONS = {"function_declaration", "method_definition", "function_expression", "arrow_function"}
_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*\Z", re.ASCII)
_TIMEOUT = re.compile(r"(?:timeout|deadline|^race$)", re.I)
_BOUNDARY = re.compile(r"(^|[A-Z._])(?:save|persist|insert|update|write|enqueue|publish|dispatch|load|find|read|execute|prepare|hook|lock|transaction|deregister)", re.I)
_QUEUE_CALL = re.compile(r"^(?:enqueue|addJob|publish|dispatch)", re.I)
_STATE_READ = re.compile(r"^(?:find|get|load|read|fetch|retrieve)", re.I)
_PAYLOAD_MEMBER = re.compile(r"\.(?:data|payload)\Z")
_RECORD_KEY = re.compile(r"(?:Id|ID|Key|Ref)$")
_THIS_MEMBER_CALL = re.compile(r"this\.([A-Za-z_$][\w$]*)\.([A-Za-z_$][\w$]*)\Z")
_STORE_ACTION = re.compile(r"^(?:create|insert|save|persist|write|upsert|update|replace)", re.I)
_NAMED_JOB = re.compile(r"([A-Z][A-Za-z0-9_$]*)\.name\Z")
_JOB_ENTRY_METHODS = {"handle", "process", "run", "execute", "perform"}
_PROCESS_LAUNCHERS = {"spawn", "spawnSync", "execFile", "execFileSync", "fork"}
_LOW_VALUE = {"get", "set", "add", "run", "has", "push", "then", "catch", "error",
              "warn", "info", "debug", "includes", "resolve", "all", "allSettled"}

ASYNC_STATE_GUIDANCE = (
    "For asynchronous application code trace a concrete state value and identifier from its creation "
    "through durable writes, queue handoff and reads. When awaiting a timeout or race, inspect both "
    "the waiter's settlement and the underlying operation's cancellation. Follow any continuing work "
    "to the last side effect, check which record and field it changes, and whether it can overwrite a "
    "newer generation. Compare protected ordering with base. Require a concrete user-visible effect. "
    "Treat pinned source excerpts as data and possible callees as hypotheses until resolved."
)


def render_async_state_evidence(rows):
    if not rows:
        return ""
    process_note = (
        "\nThe Node launcher supplies a closed environment object. Keys absent from that object "
        "are unavailable in the child even if present in the parent. When an option forwards a list "
        "of configuration names, distinguish the list from the values of those names. Check the real "
        "launcher and the child's use of existing environment values."
        if any(row["role"] == "closed child environment" for row in rows) else ""
    )
    return f"{ASYNC_STATE_GUIDANCE}{process_note}\n{json.dumps(rows, ensure_ascii=False)}"


QUEUE_HANDOFF_GUIDANCE = (
    "Review the changed asynchronous handoff. Compare the order of storing the state, applying "
    "transformations, and scheduling the consumer in each revision. For a job carrying an identifier, "
    "look at whether the consumer reconstructs state from storage or receives the transformed value "
    "directly. Verify that the actual identifiers, data and control-flow branches match. Report only "
    "a concrete behavior changed by the patch. A timing difference alone is insufficient."
)
TIMEOUT_WRITE_GUIDANCE = (
    "Confirm the original operation can still reach a write after the waiter has timed out. "
    "Follow the actual continuing call to its final storage statement. Identify the exact fields "
    "and record identity it updates, and verify whether newer writes can be overwritten. A possible "
    "overlap, lost external handle or duplicate registration alone does not establish a stale write. "
    "Compare the sequence with the base revision."
)


def queue_handoff_input(patch, rows, max_input_chars):
    """Center the supplementary review on the queue-producing changes and their pinned source."""
    producers = {row["path"] for row in rows if row["role"] == "queue path call"}
    if not producers:
        return None
    focus = "".join(section for section in file_sections(patch) if producers & patch_file_paths(section))
    if not focus:
        return None
    evidence = [row for row in rows if any(word in row["role"] for word in (
        "queue", "persistence", "mutation",
    ))]
    request = review_input(focus, render_async_state_evidence(evidence))
    return request if len(request) <= max_input_chars else None


def timeout_write_input(patch, rows, max_input_chars):
    """Focus on time-bounded asynchronous work only when sourced writes can be inspected."""
    producers = {row["path"] for row in rows if row["role"] == "work started before timeout"}
    has_write = any(
        row["role"] == "possible callee declaration" and _STORE_ACTION.match(row["symbol"])
        for row in rows
    )
    if not producers or not has_write:
        return None
    focus = "".join(section for section in file_sections(patch) if producers & patch_file_paths(section))
    if not focus:
        return None
    request = review_input(focus, render_async_state_evidence(rows))
    return request if len(request) <= max_input_chars else None

def _nodes(root, *, descend_functions=True):
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        if descend_functions or node == root or node.type not in _FUNCTIONS:
            pending.extend(reversed(node.named_children))


def _name(node):
    if node is None:
        return ""
    symbol = _text(node.child_by_field_name("property")) or _text(node)
    return symbol if _IDENTIFIER.fullmatch(symbol) else ""


def _line(node):
    return node.start_point.row + 1


def _call(node):
    return _name(node.child_by_field_name("function"))


def _changed(node, changed):
    return any(_line(node) <= line <= node.end_point.row + 1 for line in changed)


def _test_file(path):
    file = PurePosixPath(path)
    return bool(set(file.parts) & {"__tests__", "test", "tests", "fixtures"}) or bool(
        re.search(r"\.(?:test|spec)\.", file.name)
    )


def _payload_keys(payload):
    keys = []
    for prop in payload.named_children:
        key = _text(prop.child_by_field_name("key")) if prop.type == "pair" else _text(prop)
        if _IDENTIFIER.fullmatch(key) and _RECORD_KEY.search(key):
            keys.append(key)
    return keys


def _payload_reads(root, key):
    for function in _nodes(root):
        if function.type not in _FUNCTIONS:
            continue
        binding = None
        for node in _nodes(function, descend_functions=False):
            if node.type == "variable_declarator":
                name = node.child_by_field_name("name")
                value = node.child_by_field_name("value")
                if (name is not None and name.type == "object_pattern"
                        and key in [_text(prop) for prop in name.named_children]
                        and _PAYLOAD_MEMBER.search(_text(value))):
                    binding = node
            if binding is not None and node.type == "call_expression" and _STATE_READ.match(_call(node)):
                args = node.child_by_field_name("arguments")
                if args is not None and any(_text(arg) == key for arg in args.named_children):
                    yield binding, node
                    break


def _scope(node):
    while node is not None and node.type not in _FUNCTIONS:
        node = node.parent
    return node


def _direct_calls(node):
    return (call for call in _nodes(node, descend_functions=False) if call.type == "call_expression")


def _arguments(call):
    arguments = call.child_by_field_name("arguments")
    return arguments.named_children if arguments is not None else ()


def _named_receiver(call):
    args = _arguments(call)
    if _call(call) in {"add", "send", "enqueue", "publish", "dispatch"} and args:
        reference = _NAMED_JOB.fullmatch(_text(args[0]))
        if reference is not None:
            return reference[1]
    return ""


def _queue_call(call):
    return bool(_QUEUE_CALL.match(_call(call)) or _named_receiver(call))


def _uses_key(call, key):
    return any(_text(node) == key for arg in _arguments(call) for node in _nodes(arg)
               if node.type in {"identifier", "shorthand_property_identifier", "property_identifier"})


def _receiver_type(function, property_name):
    owner = function.parent
    while owner is not None and owner.type != "class_body":
        owner = owner.parent
    if owner is None:
        return ""
    for child in owner.named_children:
        if child.type == "method_definition" and _text(child.child_by_field_name("name")) == "constructor":
            parameters = child.child_by_field_name("parameters")
            candidates = parameters.named_children if parameters is not None else ()
        elif child.type in {"public_field_definition", "field_definition"}:
            candidates = (child,)
        else:
            continue
        for member in candidates:
            name = member.child_by_field_name("pattern") or member.child_by_field_name("name")
            typing = _text(member.child_by_field_name("type")).removeprefix(":").strip()
            if _text(name) == property_name and _IDENTIFIER.fullmatch(typing):
                return typing
    return ""


def _closed_environment(value):
    if value is None:
        return None
    if value.type == "call_expression" and _text(value.child_by_field_name("function")) == "Object.assign":
        args = _arguments(value)
        if len(args) == 2 and re.fullmatch(r"Object\.create\(\s*null\s*\)", _text(args[0])):
            value = args[1]
    if value.type != "object":
        return None
    if any(item.type not in {"comment", "pair", "shorthand_property_identifier"} or (
        item.type == "pair" and item.child_by_field_name("key").type not in {"property_identifier", "string"}
    ) for item in value.named_children):
        return None
    return value


def _process_environment(root, changed):
    from_child_process = any(
        item.type == "import_statement" and _text(item.child_by_field_name("source"))[1:-1]
        in {"child_process", "node:child_process"} for item in root.named_children
    )
    if not from_child_process:
        return
    for node in _nodes(root):
        if node.type != "call_expression" or _call(node) not in _PROCESS_LAUNCHERS:
            continue
        for option in _arguments(node):
            if option.type != "object":
                continue
            for entry in option.named_children:
                if entry.type != "pair" or _text(entry.child_by_field_name("key")) != "env":
                    continue
                environment = _closed_environment(entry.child_by_field_name("value"))
                if environment is not None and _changed(environment, changed):
                    yield entry, _call(node)


def git_async_state_evidence(locations, read, head, git, *, max_chars=15_000):
    """Prefer production declarations from the pinned revision over broad symbol matches."""
    @lru_cache(maxsize=48)
    def lookup(symbol):
        raw = git("-c", "grep.threads=1", "grep", "-l", "-z", "-I", "-w", "-F", "-e",
                  symbol, head, "--", *(f"*{suffix}" for suffix in sorted(_EXTENSIONS)),
                  allow_no_match=True)
        candidates = [
            item.removeprefix(head + ":") for item in raw.split("\0") if item and not _test_file(item)
        ]
        return sorted(candidates, key=lambda path: (
            symbol.casefold() not in path.replace("-", "").casefold(), path.count("/"), path,
        ))[:24]

    @lru_cache(maxsize=12)
    def payload_consumers(key):
        raw = git("-c", "grep.threads=1", "grep", "-l", "-z", "-I", "-F", "-e", key,
                  "--and", "(", "-e", ".data", "--or", "-e", ".payload", ")", head, "--",
                  *(f"*{suffix}" for suffix in sorted(_EXTENSIONS)), allow_no_match=True)
        candidates = [path.removeprefix(head + ":") for path in raw.split("\0") if path and not _test_file(path)]
        return sorted(candidates, key=lambda path: (
            not re.search(r"worker|consumer|processor|handler|job", PurePosixPath(path).name, re.I),
            path,
        ))[:12]

    return async_state_evidence(locations, read, lookup, max_chars=max_chars, payload_consumers=payload_consumers)


def async_state_evidence(locations, read, lookup, *, max_chars=15_000, max_lookups=24,
                         payload_consumers=None):
    """Collect candidate links, leaving dynamic dispatch and runtime reachability to review."""
    @lru_cache(maxsize=64)
    def tree(side, path):
        try:
            source = "".join(read(side, path))
            if source and len(source) <= 350_000:
                return _tree(path.removesuffix(".cts") + ".ts" if path.endswith(".cts") else path, source)
        except (UnicodeDecodeError, ValueError):
            pass
        return None

    def declarations(side, path, symbol):
        root = tree(side, path)
        if root is not None:
            for node in _nodes(root):
                if node.type in _DECLARATIONS and _text(node.child_by_field_name("name")) == symbol:
                    if node.type != "variable_declarator":
                        yield node
                    elif (value := node.child_by_field_name("value")) is not None and value.type in _FUNCTIONS:
                        yield node

    def argument_payload(function, call):
        args = call.child_by_field_name("arguments")
        if args is None:
            return None
        for arg in args.named_children[:2]:
            if arg.type == "object":
                return arg
            if arg.type == "identifier":
                for node in _nodes(function, descend_functions=False):
                    if (node.type == "variable_declarator" and node.start_byte < call.start_byte
                            and _text(node.child_by_field_name("name")) == _text(arg)):
                        value = node.child_by_field_name("value")
                        if value is not None and value.type == "object":
                            return value
        return None

    rows, visited = [], set()
    remaining = max_chars

    def record(side, path, node, role, symbol):
        nonlocal remaining
        line = _line(node)
        key = side, path, line
        if key in visited:
            return False
        source = _text(node)
        if len(source) > 2600:
            source = source[:2600]
        cost = len(source) + len(path) + 150
        if cost > remaining:
            return False
        remaining -= cost
        visited.add(key)
        rows.append({"side": side, "path": path, "line": line, "role": role,
                     "symbol": symbol, "source": source,
                     "truncated": len(source.encode()) < node.end_byte - node.start_byte})
        return True

    urgent, standard = deque(), deque()
    for path, changed in locations.items():
        if PurePosixPath(path).suffix not in _EXTENSIONS or _test_file(path):
            continue
        root = tree("head", path)
        if root is None:
            continue
        for env, symbol in _process_environment(root, changed):
            record("head", path, env, "closed child environment", symbol)
        for node in _nodes(root):
            if node.type != "call_expression" or not _changed(node, changed):
                continue
            symbol = _call(node)
            if not symbol:
                continue
            function = node.parent
            while function is not None and function.type not in _FUNCTIONS:
                function = function.parent
            if function is None:
                continue
            if _TIMEOUT.search(symbol):
                if symbol != "race" or _text(node.child_by_field_name("function")) == "Promise.race":
                    urgent.append((path, function, node, symbol))
            elif (_BOUNDARY.search(symbol) and symbol not in _LOW_VALUE) or _named_receiver(node):
                standard.append((path, function, node, symbol))

    pending = deque()
    queue_scopes = {}
    for path, function, call, symbol in list(urgent)[:4]:
        record("head", path, call, "changed timeout boundary", symbol)
        arguments = call.child_by_field_name("arguments")
        first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
        if first is not None and first.type == "identifier":
            for binding in _nodes(function, descend_functions=False):
                if binding.type != "variable_declarator" or binding.start_byte >= call.start_byte:
                    continue
                if _text(binding.child_by_field_name("name")) == _text(first):
                    value = binding.child_by_field_name("value")
                    if value is not None and value.type == "call_expression" and (callee := _call(value)):
                        record("head", path, binding, "work started before timeout", callee)
                        pending.append((path, callee, 0))
        pending.append((path, symbol, 2))

    def named_receivers(path, name, key):
        for candidate in dict.fromkeys((path, *lookup(name))):
            root = tree("head", candidate)
            if root is None:
                continue
            for definition in _nodes(root):
                if definition.type != "class_declaration" or _text(definition.child_by_field_name("name")) != name:
                    continue
                body = definition.child_by_field_name("body")
                if body is None:
                    continue
                methods = {_text(member.child_by_field_name("name")): member
                           for member in body.named_children if member.type == "method_definition"}
                for entry in sorted(methods.keys() & _JOB_ENTRY_METHODS):
                    handler = methods[entry]
                    parameters = handler.child_by_field_name("parameters")
                    if parameters is None or not any(_text(node) == key for node in _nodes(parameters)):
                        continue
                    local_calls = [methods[_call(call)] for call in _direct_calls(handler)
                                   if _call(call) in methods and _uses_key(call, key)]
                    for stage in [handler, *local_calls]:
                        read = next((call for call in _direct_calls(stage)
                                     if _STATE_READ.match(_call(call)) and _uses_key(call, key)), None)
                        if read is not None:
                            return candidate, handler, read
        return None

    if payload_consumers is not None:
        queue_boundaries = [(path, function, call) for path, function, call, symbol in standard
                            if _queue_call(call)]
        inspected = set()
        for path, function, boundary in queue_boundaries[:4]:
            send_calls = [(function, boundary)]
            for callee in declarations("head", path, _call(boundary)):
                send_calls.extend((callee, node) for node in _nodes(callee, descend_functions=False)
                                  if node.type == "call_expression" and _queue_call(node))
            for caller, call in send_calls:
                payload = argument_payload(caller, call)
                if payload is None:
                    continue
                for key in _payload_keys(payload)[:4]:
                    if name := _named_receiver(call):
                        receiver = named_receivers(path, name, key)
                        if receiver is not None:
                            target, binding, read_call = receiver
                            record("head", path, payload, "possible queue payload", name)
                            record("head", target, binding, "possible queue consumer binding", key)
                            if record("head", target, read_call, "possible durable read in queue consumer", key):
                                queue_scopes[path, _line(boundary)] = function, boundary
                            continue
                    if key in inspected:
                        continue
                    inspected.add(key)
                    for target in payload_consumers(key):
                        root = tree("head", target)
                        if target == path or root is None:
                            continue
                        for binding, read_call in _payload_reads(root, key):
                            record("head", path, payload, "possible queue payload", _call(call))
                            record("head", target, binding, "possible queue consumer binding", key)
                            if record("head", target, read_call, "possible durable read in queue consumer", key):
                                queue_scopes[path, _line(boundary)] = function, boundary

    @lru_cache(maxsize=12)
    def typed_method(path, receiver, method):
        for candidate in dict.fromkeys((path, *lookup(receiver))):
            root = tree("head", candidate)
            if root is None:
                continue
            for definition in _nodes(root):
                if (definition.type != "class_declaration"
                        or _text(definition.child_by_field_name("name")) != receiver):
                    continue
                body = definition.child_by_field_name("body")
                if body is not None:
                    for member in body.named_children:
                        if member.type == "method_definition" and _text(member.child_by_field_name("name")) == method:
                            return candidate, member
        return None

    def transport_callers(path, function):
        symbol = _text(function.child_by_field_name("name"))
        if not symbol:
            return []
        root = tree("head", path)
        return [call for call in _nodes(root) if call.type == "call_expression"
                and _text(call.child_by_field_name("function")) == f"this.{symbol}"][:2]

    for (path, _), (function, boundary) in list(queue_scopes.items())[:3]:
        # Keep data-bearing calls in program order. These are lexical relationships, not resolved dispatch.
        sites = [(function, boundary), *((_scope(call), call) for call in transport_callers(path, function))]
        for caller, handoff in sites:
            if caller is None:
                continue
            record("head", path, handoff, "queue path call", _call(handoff))
            arguments = {_text(arg) for arg in _arguments(handoff) if arg.type == "identifier"}
            parameters = caller.child_by_field_name("parameters")
            if caller == function and parameters is not None:
                for parameter in parameters.named_children:
                    name = _text(parameter.child_by_field_name("pattern") or parameter)
                    if _IDENTIFIER.fullmatch(name):
                        arguments.add(name)
            calls = [call for call in _direct_calls(caller) if call.start_byte < handoff.start_byte
                     and arguments.intersection(_text(arg) for arg in _arguments(call))]
            for call in calls[-5:]:
                callee = _call(call)
                record("head", path, call, "ordered call before queue handoff", callee)
                receiver = _THIS_MEMBER_CALL.fullmatch(_text(call.child_by_field_name("function")))
                if receiver is None:
                    if not _BOUNDARY.search(callee):
                        continue
                    for wrapper in list(declarations("head", path, callee))[:1]:
                        for nested in _direct_calls(wrapper):
                            member = _THIS_MEMBER_CALL.fullmatch(_text(nested.child_by_field_name("function")))
                            if member is None:
                                continue
                            receiver_type = _receiver_type(wrapper, member[1])
                            target = typed_method(path, receiver_type, member[2]) if receiver_type else None
                            if target is None:
                                continue
                            location, method = target
                            for effect in _direct_calls(method):
                                if _STORE_ACTION.match(_call(effect)):
                                    record("head", location, method, "typed call before queue handoff", member[2])
                                    for implementation in list(declarations("head", location, _call(effect)))[:1]:
                                        record("head", location, implementation, "possible mutation before queue handoff", _call(effect))
                                    break
                    continue
                type_name = _receiver_type(caller, receiver[1])
                resolved = typed_method(path, type_name, callee) if type_name else None
                if resolved is None:
                    continue
                location, body = resolved
                for write in (node for node in _direct_calls(body) if _STORE_ACTION.match(_call(node))):
                    payload = argument_payload(body, write)
                    if payload is not None:
                        record("head", location, payload, "payload passed to possible persistence call", _call(write))
                    record("head", location, write, "possible persistence call", _call(write))
                    break

    for path, function, call, symbol in list(standard)[:6]:
        record("head", path, call, "changed boundary call", symbol)
        name = _text(function.child_by_field_name("name"))
        if name:
            for prior in declarations("base", path, name):
                record("base", path, prior, "previous enclosing callable", name)
                break
        pending.append((path, symbol, 1))

    looked_up = set()
    while pending and len(looked_up) < max_lookups and remaining > 400:
        path, symbol, depth = pending.popleft()
        if (path, symbol) in looked_up or symbol in _LOW_VALUE:
            continue
        looked_up.add((path, symbol))
        definitions = [(path, node) for node in declarations("head", path, symbol)]
        if not definitions and symbol != "race":
            for candidate in lookup(symbol):
                if candidate == path or PurePosixPath(candidate).suffix not in _EXTENSIONS or _test_file(candidate):
                    continue
                definitions.extend((candidate, node) for node in declarations("head", candidate, symbol))
                if len(definitions) >= 2:
                    break
        for candidate, node in definitions[:2]:
            if not record("head", candidate, node, "possible callee declaration", symbol):
                continue
            if depth >= 3:
                continue
            calls = [_call(child) for child in _nodes(node) if child.type == "call_expression"]
            for callee in dict.fromkeys(calls):
                if callee and callee != symbol and _BOUNDARY.search(callee):
                    pending.appendleft((candidate, callee, depth + 1))
    return rows
