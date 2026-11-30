"""Show exact source-order bindings for same-type arguments at changed Rust constructors."""

from bisect import bisect_left
import json
import re


_NON_CODE = re.compile(
    r'//[^\n]*|/\*|r(?P<hash>\#{0,255})".*?"(?P=hash)|"(?:\\.|[^"\\])*"|'
    r"'(?:\\.|[^'\\\n])'",
    re.DOTALL,
)
_BLOCK_MARKER = re.compile(r"/\*|\*/")
_CALL = re.compile(r"\b([A-Z][A-Za-z0-9_]*)::new\s*\(")
_PARAMETER = re.compile(r"([a-z][A-Za-z0-9_]*)\s*:\s*([A-Za-z0-9_:]+(?:\s*<\s*[A-Za-z0-9_:]+\s*>)?)")
_ARGUMENT = re.compile(
    r"(?:[a-z][A-Za-z0-9_]*\.)*([a-z][A-Za-z0-9_]*)"
    r"(?:\.map\(\|([a-z][A-Za-z0-9_]*)\|\s*\2\.into\(\)\))?"
)
_DEFAULT = re.compile(r"\b([a-z][A-Za-z0-9_]*)\s*:\s*\1\.unwrap_or(?:_else)?\s*\(")
_PAIRS = {"(": ")", "[": "]", "{": "}"}


def _masked(source):
    pieces = []
    cursor = 0
    while match := _NON_CODE.search(source, cursor):
        end = match.end()
        if match[0] == "/*":
            depth = 1
            for marker in _BLOCK_MARKER.finditer(source, end):
                depth += 1 if marker[0] == "/*" else -1
                if depth == 0:
                    end = marker.end()
                    break
            else:
                end = len(source)
        pieces.extend((source[cursor:match.start()], re.sub(r"[^\n]", " ", source[match.start():end])))
        cursor = end
    pieces.append(source[cursor:])
    return "".join(pieces)


def _arguments(code, opening):
    """Split a single balanced call or simple signature."""
    stack = [_PAIRS[code[opening]]]
    start = opening + 1
    arguments = []
    for i in range(start, min(len(code), opening + 4096)):
        char = code[i]
        if char in _PAIRS:
            stack.append(_PAIRS[char])
        elif char in ")]}":
            if stack.pop() != char:
                return None
            if not stack:
                tail = code[start:i].strip()
                if tail:
                    arguments.append(tail)
                return i, arguments
        elif char == "," and len(stack) == 1:
            arguments.append(code[start:i].strip())
            start = i + 1
    return None


def _constructor_defaults(source, code, signature_end):
    body_start = re.match(r"\s*->\s*Self\s*\{", code[signature_end + 1:signature_end + 100])
    if body_start is None:
        return {}
    opening = signature_end + body_start.end()
    body = _arguments(code, opening)
    if body is None:
        return {}
    defaults = {}
    ambiguous = set()
    for match in _DEFAULT.finditer(code, opening + 1, body[0]):
        parsed = _arguments(code, match.end() - 1)
        if parsed is None or parsed[0] >= body[0] or parsed[0] - match.start() > 180:
            continue
        name = match[1]
        if name in defaults:
            ambiguous.add(name)
            continue
        defaults[name] = {
            "line": code.count("\n", 0, match.start()) + 1,
            "source": source[match.start():parsed[0] + 1],
        }
    return {name: value for name, value in defaults.items() if name not in ambiguous}


def rust_forwarding_observations(locations, read, find_impls):
    """Return compact source observations, leaving name resolution to the reviewer."""
    constructors = {}

    def lookup(symbol):
        if symbol not in constructors:
            definitions = []
            paths = find_impls(symbol)
            if len(paths) > 12:
                constructors[symbol] = None
                return None
            for path in paths:
                source = "".join(read("head", path))
                code = _masked(source)
                for impl in re.finditer(rf"\bimpl\s+{symbol}\s*{{", code):
                    signature = re.search(r"\bfn\s+new\s*\(", code[impl.end():impl.end() + 2000])
                    if signature is None or re.search(r"[{}]", code[impl.end():impl.end() + signature.start()]):
                        continue
                    opening = impl.end() + signature.end() - 1
                    parsed = _arguments(code, opening)
                    if parsed:
                        end, parameters = parsed
                        definitions.append((path, code.count("\n", 0, opening) + 1,
                                            parameters, _constructor_defaults(source, code, end)))
            constructors[symbol] = definitions[0] if len(definitions) == 1 else None
        return constructors[symbol]

    observations = []
    for path, lines in locations.items():
        if not path.endswith(".rs"):
            continue
        changed = sorted(line for line, status in lines.items() if status == "changed_line")
        if not changed:
            continue
        code = _masked("".join(read("head", path)))
        for match in _CALL.finditer(code):
            start = code.count("\n", 0, match.start()) + 1
            index = bisect_left(changed, start)
            if index == len(changed) or changed[index] > start + 80:
                continue
            parsed = _arguments(code, match.end() - 1)
            if parsed is None:
                continue
            end, arguments = parsed
            if changed[index] > code.count("\n", 0, end) + 1:
                continue
            expressions = [_ARGUMENT.fullmatch(re.sub(r"\s+", "", arg)) for arg in arguments]
            if sum(item is not None for item in expressions) < 2:
                continue
            definition = lookup(match[1])
            if definition is None or len(definition[2]) != len(arguments):
                continue
            definition_path, definition_line, parameters, defaults = definition
            pairs = []
            for position in range(len(arguments) - 1):
                first, second = (_PARAMETER.fullmatch(p) for p in parameters[position:position + 2])
                left, right = expressions[position:position + 2]
                if not all((first, second, left, right)):
                    continue
                if first[1] == second[1] or first[1] != right[1] or second[1] != left[1]:
                    continue
                if re.sub(r"\s+", "", first[2]) != re.sub(r"\s+", "", second[2]):
                    continue
                pairs.append({"positions": [position + 1, position + 2],
                              "parameters": [first[1], second[1]], "passed": [left[1], right[1]]})
            if pairs:
                observation = {"path": path, "line": start, "constructor": match[1] + "::new",
                               "definition": {"path": definition_path, "line": definition_line}, "pairs": pairs}
                matched_defaults = {name: defaults[name] for pair in pairs for name in pair["parameters"]
                                    if name in defaults}
                if matched_defaults:
                    observation["default_expressions"] = matched_defaults
                observations.append(observation)
                if len(observations) == 3:
                    return observations
    return observations


def rust_forwarding_guidance(rows):
    defaults = ("Use the listed constructor field expressions to check omitted arguments.\n"
                if any("default_expressions" in row for row in rows) else "")
    return (
        "Pinned Rust source order at a changed constructor call. Confirm the constructor resolves to the "
        "listed definition and check which public route reaches the call and what each role changes. "
        "Check explicit values and defaulted calls separately.\n"
        + defaults
        + json.dumps(rows, separators=(",", ":"))
    )
