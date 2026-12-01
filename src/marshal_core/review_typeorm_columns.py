"""Match changed TypeORM decorators to an integrity-pinned PostgreSQL driver."""

import json
import re

from marshal_core.review_js_dependencies import MAX_JS_SOURCE_BYTES, _literal, _pin, _text, _tree
from marshal_core.review_package_artifact import _lock_verification, _read_archive
from marshal_core.review_package_constructor import _descendants, _package_identity

_PACKAGES = {"typeorm", "@n8n/typeorm"}
_DRIVER = "driver/postgres/PostgresDriver.js"
_VALIDATOR = "metadata-builder/EntityMetadataValidator.js"
_TYPE_TEST = re.compile(r"""column\.type\s*===\s*(?:['"]([\w -]+)['"]|[A-Z][A-Za-z]*)""")
_STRING_RETURN = re.compile(r"""\{\s*return\s+['"][\w -]+['"];?\s*\}""")


def _postgres_types(read):
    driver = _tree("PostgresDriver.js", read(_DRIVER))
    nodes = list(_descendants(driver))
    lists = [node.child_by_field_name("right") for node in nodes
             if node.type == "assignment_expression"
             and _text(node.child_by_field_name("left")) == "this.supportedDataTypes"]
    methods = [node for node in nodes if node.type == "method_definition"
               and _text(node.child_by_field_name("name")) == "normalizeType"]
    if len(lists) != 1 or lists[0].type != "array" or len(methods) != 1:
        raise ValueError("PostgreSQL driver type surface is unavailable")
    supported = {_literal(item) for item in lists[0].named_children if item.type != "comment"}
    body = methods[0].child_by_field_name("body")
    statements = [node for node in body.named_children if node.type != "comment"]
    if not statements or statements[0].type != "if_statement":
        raise ValueError("unsupported PostgreSQL type normalization")
    pending = statements
    while pending:
        node = pending.pop(0)
        if node.type == "return_statement":
            if re.sub(r"\s+", "", _text(node)) == 'returncolumn.type||"";':
                break
            raise ValueError("unsupported PostgreSQL type normalization fallback")
        if node.type == "statement_block":
            pending = list(node.named_children) + pending
            continue
        if node.type != "if_statement":
            raise ValueError("unsupported PostgreSQL type normalization")
        condition = _text(node.child_by_field_name("condition")).strip()[1:-1]
        terms = [_TYPE_TEST.fullmatch(term.strip()) for term in condition.split("||")]
        if not all(terms) or not _STRING_RETURN.fullmatch(_text(node.child_by_field_name("consequence"))):
            raise ValueError("unsupported PostgreSQL type normalization branch")
        supported.update(term[1] for term in terms if term[1] is not None)
        alternative = node.child_by_field_name("alternative")
        if alternative is not None:
            pending = list(alternative.named_children) + pending
    else:
        raise ValueError("missing PostgreSQL type normalization fallback")
    validator = read(_VALIDATOR)
    if not re.search(
        r"if\s*\(\s*(?:driver\.supportedDataTypes\.indexOf\(normalizedColumn\)\s*===\s*-1|"
        r"!driver\.supportedDataTypes\.includes\(normalizedColumn\))\s*\)\s*\{?\s*"
        r"throw new (?:[\w$]+\.)?DataTypeNotSupportedError\s*\(",
        validator,
    ):
        raise ValueError("artifact does not establish metadata rejection")
    return supported


def _column_literals(path, source, package):
    tree = _tree(path, source)
    bindings = set()
    for statement in tree.named_children:
        if statement.type != "import_statement" or _literal(statement.child_by_field_name("source")) != package:
            continue
        if any(child.type == "type" for child in statement.children):
            continue
        for child in _descendants(statement):
            if (child.type == "import_specifier" and _text(child.child_by_field_name("name")) == "Column"
                    and not any(token.type == "type" for token in child.children)):
                bindings.add(_text(child.child_by_field_name("alias") or child.child_by_field_name("name")))
    for node in _descendants(tree):
        if node.type != "decorator" or node.parent.type != "public_field_definition":
            continue
        owner = node.parent.parent.parent
        if owner.type != "class_declaration" or owner.parent.type not in {"program", "export_statement"}:
            continue
        call = next((child for child in node.named_children if child.type == "call_expression"), None)
        if call is None or _text(call.child_by_field_name("function")) not in bindings:
            continue
        args = [item for item in call.child_by_field_name("arguments").named_children if item.type != "comment"]
        if len(args) != 1:
            continue
        argument = args[0]
        if argument.type == "object":
            fields = [item for item in argument.named_children if item.type != "comment"]
            if any(item.type != "pair" for item in fields):
                continue
            types = [item.child_by_field_name("value") for item in fields
                     if _text(item.child_by_field_name("key")) in {"type", "'type'", '"type"'}]
            if len(types) != 1:
                continue
            [argument] = types
        if argument.type == "string":
            identity = (_text(owner.child_by_field_name("name")), _text(node.parent.child_by_field_name("name")))
            yield identity, argument.start_point.row + 1, _literal(argument)


def git_typeorm_column_observations(locations, archives, tracked, source, before):
    """Return only changed literals rejected under the pinned PostgreSQL contract."""
    facts = []
    for archive in archives:
        with _read_archive(archive) as (manifest, _, read, digests):
            package, version = _package_identity(manifest)
            if package not in _PACKAGES:
                continue
            try:
                supported = _postgres_types(read)
            except ValueError:
                continue
            for path, lines in sorted(locations.items()):
                if not path.endswith(".ts"):
                    continue
                text = source(path)
                if not text or package not in text or len(text.encode()) > MAX_JS_SOURCE_BYTES:
                    continue
                try:
                    previous_source = before(path)
                    previous = {identity: value for identity, _, value in
                                _column_literals(path, previous_source, package)} if previous_source else {}
                    rejected = [(identity, line, value) for identity, line, value in _column_literals(path, text, package)
                                if lines.get(line) == "changed_line" and value not in supported
                                and previous.get(identity) != value]
                    if not rejected:
                        continue
                    pin = _pin(path, package, tracked, source, allow_pnpm=True)
                    if pin.version != version or not pin.integrity or (
                        pin.constraint is not None and pin.constraint.stale_declaration is not None
                    ):
                        continue
                    integrity = _lock_verification(pin.integrity, digests)
                    if integrity["status"] != "matched":
                        continue
                except (ValueError, RecursionError, TypeError, KeyError):
                    continue
                for (entity, field), line, value in rejected:
                    facts.append({"file": path, "line": line, "entity": entity, "field": field,
                                  "type": value, "dialect": "postgres", "package": package,
                                  "version": version, "lock_path": pin.path, "lock_line": pin.line,
                                  "archive_sha256": digests["sha256"].hex(),
                                  "driver": _DRIVER, "validator": _VALIDATOR})
                    if len(facts) == 12:
                        return facts
    return facts


def typeorm_column_guidance(rows):
    return (
        "Integrity-pinned TypeORM PostgreSQL metadata contracts. The listed explicit column "
        "strings are unchanged by the archive's normalization and absent from its supported types. "
        "The archived validator rejects them when it builds metadata with that driver. Check that "
        "the entity is registered on a PostgreSQL connection before claiming a startup failure. "
        "Keep the trigger and effect explicitly scoped to PostgreSQL. Any statement about another "
        "driver needs independent evidence. Keep entity metadata validation distinct from migrations.\n"
        + json.dumps(rows, ensure_ascii=False)
    )
