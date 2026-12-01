"""Resolve changed TypeScript constructor calls to pinned local declarations."""

from functools import lru_cache
import json
from pathlib import PurePosixPath
import posixpath
import re

from marshal_core.review_js_dependencies import _text, _tree

_STRING_OR_COMMENT = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/')
_STRING_OR_TRAILING_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])')
_SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts")


def _walk(root):
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.named_children))


def _config(source):
    stripped = _STRING_OR_COMMENT.sub(lambda match: match[0] if match[0].startswith('"') else " ", source)
    strict = _STRING_OR_TRAILING_COMMA.sub(lambda match: "" if match[0] == "," else match[0], stripped)
    try:
        return json.loads(strict)
    except ValueError:
        return {}


def _resolve(path, specifier, read):
    current = PurePosixPath(path).parent
    if specifier.startswith(("./", "../")):
        bases = [str(current / specifier)]
    else:
        bases = []
        for directory in (current, *current.parents):
            raw = "".join(read("head", str(directory / "tsconfig.json")))
            if not raw:
                continue
            data = _config(raw)
            options = data.get("compilerOptions", {}) if isinstance(data, dict) else {}
            aliases = options.get("paths", {}) if isinstance(options, dict) else {}
            base_url = options.get("baseUrl", ".") if isinstance(options, dict) else "."
            if not isinstance(aliases, dict) or not isinstance(base_url, str):
                return None
            for pattern, targets in sorted(aliases.items(), key=lambda entry: (-len(entry[0].split("*")[0]), entry[0])):
                prefix, wildcard, suffix = pattern.partition("*")
                if not isinstance(targets, list):
                    continue
                if pattern == specifier:
                    capture = ""
                elif wildcard and specifier.startswith(prefix) and specifier.endswith(suffix):
                    capture = specifier[len(prefix):len(specifier) - len(suffix)]
                else:
                    continue
                bases = [str(directory / base_url / target.replace("*", capture))
                         for target in targets if isinstance(target, str)]
                if bases:
                    break
            break
    for base in bases:
        base = posixpath.normpath(base)
        if base.startswith(("../", "/")):
            continue
        root = base.removesuffix(".js").removesuffix(".mjs").removesuffix(".cjs")
        for candidate in (base, *(root + suffix for suffix in _SOURCE_SUFFIXES),
                          *(posixpath.join(base, "index" + suffix) for suffix in _SOURCE_SUFFIXES)):
            if candidate.endswith(_SOURCE_SUFFIXES) and read("head", candidate):
                return candidate
    return None


def _imports(root):
    bindings = {}
    for statement in root.named_children:
        if statement.type != "import_statement":
            continue
        specifier = _text(statement.child_by_field_name("source"))[1:-1]
        for node in _walk(statement):
            if node.type != "import_specifier":
                continue
            name = node.child_by_field_name("name")
            alias = node.child_by_field_name("alias") or name
            if name is not None and alias is not None:
                bindings[_text(alias)] = specifier, _text(name)
    return bindings


def _minimum_constructor(root, name, exported):
    for statement in root.named_children:
        if exported and statement.type != "export_statement":
            continue
        klass = statement.child_by_field_name("declaration") if statement.type == "export_statement" else statement
        if klass is None or klass.type != "class_declaration" or _text(klass.child_by_field_name("name")) != name:
            continue
        body = klass.child_by_field_name("body")
        methods = [node for node in body.named_children if _text(node.child_by_field_name("name")) == "constructor"]
        if len(methods) != 1 or methods[0].type != "method_definition":
            return None
        method = methods[0]
        if any(child.type in {"private", "protected"} for node in method.children
               for child in node.children if node.type == "accessibility_modifier"):
            return None
        parameters = method.child_by_field_name("parameters")
        params = [node for node in parameters.named_children if node.type != "comment"]
        if any(node.type not in {"required_parameter", "optional_parameter"} for node in params):
            return None
        required = [i for i, node in enumerate(params, 1)
                    if node.type == "required_parameter" and node.child_by_field_name("value") is None
                    and (pattern := node.child_by_field_name("pattern")) is not None
                    and pattern.type != "rest_pattern"]
        return method.start_point.row + 1, max(required, default=0)
    return None


def _shadowed(root, name):
    for node in _walk(root):
        if node.type not in {"variable_declarator", "required_parameter", "optional_parameter",
                             "function_declaration", "function_expression", "class"}:
            continue
        binding = node.child_by_field_name("name") or node.child_by_field_name("pattern")
        if binding is not None and any(_text(part) == name for part in _walk(binding)
                                       if part.type in {"identifier", "shorthand_property_identifier_pattern"}):
            return True
    return False


def constructor_arity_observations(locations, read, *, deletion_anchors=None):
    """Inspect directly bound class calls. Skip indirect exports, overloads and spread arguments."""
    read = lru_cache(maxsize=96)(read)

    @lru_cache(maxsize=32)
    def parse(path):
        source = "".join(read("head", path))
        if not source or len(source) > 500_000:
            return None
        try:
            return _tree(path.removesuffix(".cts") + ".ts" if path.endswith(".cts") else path, source)
        except ValueError:
            return None

    rows = []
    for path, locations_by_line in locations.items():
        if not path.endswith(_SOURCE_SUFFIXES):
            continue
        root = parse(path)
        if root is None:
            continue
        bindings = _imports(root)
        shadowed = lru_cache(maxsize=64)(lambda name: _shadowed(root, name))
        for call in _walk(root):
            if call.type != "new_expression":
                continue
            arguments = call.child_by_field_name("arguments")
            span = range(call.start_point.row + 1, call.end_point.row + 2)
            anchor = next((line for line in span if locations_by_line.get(line) == "changed_line"), None)
            anchor_kind = "changed_line"
            if anchor is None and arguments is not None:
                deletions = (deletion_anchors or {}).get(path, ())
                anchor = next((line for line in range(arguments.start_point.row + 2, arguments.end_point.row + 2)
                               if line in deletions), None)
                anchor_kind = "deletion_anchor"
            if anchor is None:
                continue
            constructor = call.child_by_field_name("constructor")
            if constructor is None or constructor.type != "identifier":
                continue
            name = _text(constructor)
            if shadowed(name):
                continue
            owner, declaration = path, name
            if name in bindings:
                specifier, declaration = bindings[name]
                owner = _resolve(path, specifier, read)
            if not owner or (target := parse(owner)) is None:
                continue
            signature = _minimum_constructor(target, declaration, name in bindings)
            if signature is None:
                continue
            args = [arg for arg in arguments.named_children if arg.type != "comment"] if arguments is not None else []
            if any(arg.type == "spread_element" for arg in args):
                continue
            line, minimum = signature
            if len(args) < minimum:
                rows.append({"path": path, "line": anchor, "call_line": call.start_point.row + 1,
                             "constructor": name, "declaration_path": owner, "declaration_line": line,
                             "required_arguments": minimum, "supplied_arguments": len(args),
                             **({"anchor_kind": anchor_kind} if anchor_kind == "deletion_anchor" else {})})
                if len(rows) == 12:
                    return rows
    return rows


def render_constructor_arity(rows):
    if not rows:
        return ""
    return (
        "Pinned TypeScript constructor bindings and argument counts. Check that the affected path is "
        "in the project's TypeScript or test build before reporting its actual effect. "
        "The evidence records its changed argument list and the directly bound source declaration.\n"
        + json.dumps(rows, ensure_ascii=False)
    )
