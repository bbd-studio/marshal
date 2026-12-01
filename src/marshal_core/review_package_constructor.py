"""Check a require/default constructor fallback against an integrity-pinned npm ESM entry."""

from marshal_core.review_js_dependencies import (
    JS_SUFFIXES, MAX_JS_SOURCE_BYTES, _entry, _literal, _pin, _text, _tree, esm_export_surface,
)
from marshal_core.review_package_artifact import _entry_status, _lock_verification, _read_archive


def _descendants(tree):
    pending = [tree]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.named_children))


def _direct_require(node):
    if node is None or node.type != "call_expression" or _text(node.child_by_field_name("function")) != "require":
        return None
    arguments = node.child_by_field_name("arguments")
    if arguments is None or len(arguments.named_children) != 1:
        return None
    try:
        return _literal(arguments.named_children[0])
    except ValueError:
        return None


def _default_fallback(node):
    if node is None or node.type != "binary_expression" or _text(node.child_by_field_name("operator")) != "??":
        return None
    left = node.child_by_field_name("left")
    if left is None or left.type != "member_expression" or _text(left.child_by_field_name("property")) != "default":
        return None
    default = _direct_require(left.child_by_field_name("object"))
    module = _direct_require(node.child_by_field_name("right"))
    return module if module == default else None


def _same_block_expression(statement):
    if statement.type == "expression_statement":
        expressions = [node for node in statement.named_children if node.type != "comment"]
        if len(expressions) != 1:
            return None
        [expression] = expressions
        if expression.type == "assignment_expression":
            return expression.child_by_field_name("right")
        return expression
    if statement.type == "return_statement" and len(statement.named_children) == 1:
        return statement.named_children[0]
    return None


def _constructor_uses(path, source, module):
    grammar_path = path.removesuffix(".cts") + ".ts" if path.endswith(".cts") else path
    tree = _tree(grammar_path, source)
    require_refs = [node for node in _descendants(tree) if node.type == "identifier" and _text(node) == "require"]
    # Non-call uses can signal local shadowing or rebinding of Node's require.
    if any(node.parent is None or node.parent.type != "call_expression"
           or node.parent.child_by_field_name("function") != node for node in require_refs):
        return []
    uses = []
    for block in _descendants(tree):
        if block.type not in {"program", "statement_block"}:
            continue
        candidates = {}
        for statement in block.named_children:
            if statement.type == "lexical_declaration" and statement.children[0].type == "const":
                for child in statement.named_children:
                    if child.type != "variable_declarator":
                        continue
                    name = child.child_by_field_name("name")
                    value = child.child_by_field_name("value")
                    if name is not None and name.type == "identifier" and _default_fallback(value) == module:
                        candidates[_text(name)] = child.start_point.row + 1
            expression = _same_block_expression(statement)
            if expression is None or expression.type != "new_expression":
                continue
            constructor = _text(expression.child_by_field_name("constructor"))
            if constructor in candidates:
                uses.append({"binding": constructor, "require_line": candidates[constructor],
                             "constructor_line": expression.start_point.row + 1})
    return uses


def _package_identity(manifest):
    name, version = manifest.get("name"), manifest.get("version")
    if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
        raise ValueError("npm archive must declare its package name and version")
    return name, version


def _constructor_surface(manifest, entries, read):
    name, _ = _package_identity(manifest)
    entry = _entry(manifest, name, name, require=True)
    if _entry_status(entries, entry) != "present":
        raise ValueError("selected require entry is unavailable")
    surface = esm_export_surface(entry, manifest, entries, read)
    if surface.failure is not None or surface.import_gap:
        raise ValueError("could not establish a working ESM surface")
    exports = surface.exports | set(surface.ambiguous or ()) | (surface.unresolved or set())
    return entry, exports


_LOADING_CONDITION = "Node successfully loads this ESM entry through its built-in synchronous require"


def check_package_constructor(source_path, archive, integrity):
    """Report a non-constructor only for a matched archive and verified ESM export surface."""
    with source_path.open("rb") as handle:
        data = handle.read(MAX_JS_SOURCE_BYTES + 1)
    if len(data) > MAX_JS_SOURCE_BYTES:
        raise ValueError("consumer source exceeds the JavaScript size limit")
    with _read_archive(archive) as (manifest, entries, read, digests):
        name, version = _package_identity(manifest)
        provenance = _lock_verification(integrity, digests)
        result = {"package": name, "version": version, "source": str(source_path), "lock_integrity": provenance}
        if provenance["status"] != "matched":
            return {**result, "status": "unavailable", "uses": []}
        uses = _constructor_uses(source_path.name, data.decode(), name)
        if not uses:
            return {**result, "status": "no_matching_use", "uses": []}
        try:
            entry, available = _constructor_surface(manifest, entries, read)
        except (ValueError, RecursionError, TypeError, KeyError) as error:
            return {**result, "status": "unavailable", "reason": str(error), "uses": uses}
        result.update(entry=entry, exports=sorted(available), uses=uses)
        if {"default", "module.exports"} & available:
            return {**result, "status": "undetermined"}
        return {**result, "status": "nonconstructible_namespace", "condition": _LOADING_CONDITION}


def git_package_constructor_observations(locations, archives, tracked, source):
    """Match changed consumers to nominated release archives using the pinned head lockfile."""
    observations = []
    paths = [path for path in sorted(locations) if path.endswith((*JS_SUFFIXES, ".cjs", ".cts"))]
    for archive in archives:
        with _read_archive(archive) as (manifest, entries, read, digests):
            name, version = _package_identity(manifest)
            surface = None
            for path in paths:
                text = source(path)
                if not text or name not in text or len(text.encode()) > MAX_JS_SOURCE_BYTES:
                    continue
                try:
                    uses = [
                        use for use in _constructor_uses(path, text, name)
                        if any(locations[path].get(use[key]) == "changed_line"
                               for key in ("require_line", "constructor_line"))
                    ]
                    if not uses:
                        continue
                    pin = _pin(path, name, tracked, source)
                    if (pin.version != version or pin.integrity is None
                            or (pin.constraint is not None and pin.constraint.stale_declaration is not None)):
                        continue
                    provenance = _lock_verification(pin.integrity, digests)
                    if provenance["status"] != "matched":
                        continue
                    if surface is None:
                        surface = _constructor_surface(manifest, entries, read)
                    entry, exports = surface
                except (ValueError, RecursionError, TypeError, KeyError):
                    continue
                if {"default", "module.exports"} & exports:
                    continue
                observations.append({
                    "file": path, "package": name, "version": version, "entry": entry, "exports": sorted(exports),
                    "lock_path": pin.path, "lock_line": pin.line, "lock_integrity": provenance, "uses": uses,
                    "condition": _LOADING_CONDITION,
                })
                if len(observations) == 12:
                    return observations
    return observations
