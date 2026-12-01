"""Resolve the local bindings that a JavaScript ESM export clause can name."""

_FUNCTIONS = {
    "function_declaration", "function_expression", "generator_function",
    "generator_function_declaration", "arrow_function", "method_definition",
}
_CLASSES = {"class", "class_declaration", "class_static_block"}


def _identifier(node):
    name = node.text.decode()
    if "\\" in name:
        raise ValueError("escaped local binding names are outside the export check")
    return name


def _pattern_names(node):
    if node.type in {"identifier", "shorthand_property_identifier_pattern"}:
        yield _identifier(node)
    elif node.type in {"assignment_pattern", "object_assignment_pattern"}:
        yield from _pattern_names(node.child_by_field_name("left"))
    elif node.type == "pair_pattern":
        yield from _pattern_names(node.child_by_field_name("value"))
    elif node.type in {"object_pattern", "array_pattern", "rest_pattern"}:
        for child in node.named_children:
            if child.type != "comment":
                yield from _pattern_names(child)
    else:
        raise ValueError("unsupported local export binding pattern")


def _variable_names(node):
    for declarator in node.named_children:
        if declarator.type == "variable_declarator":
            yield from _pattern_names(declarator.child_by_field_name("name"))


def _import_names(statement):
    clause = next((node for node in statement.named_children if node.type == "import_clause"), None)
    if clause is None:
        return
    for node in clause.named_children:
        if node.type == "identifier":
            yield _identifier(node)
        elif node.type == "namespace_import":
            yield from (_identifier(child) for child in node.named_children if child.type == "identifier")
        elif node.type == "named_imports":
            for specifier in node.named_children:
                if specifier.type != "import_specifier":
                    continue
                local = specifier.child_by_field_name("alias") or specifier.child_by_field_name("name")
                yield _identifier(local)


def _hoisted_vars(tree):
    pending = list(tree.named_children)
    while pending:
        node = pending.pop()
        if node.type in _FUNCTIONS or node.type in _CLASSES or node.type == "lexical_declaration":
            continue
        if node.type == "variable_declaration":
            yield from _variable_names(node)
            continue
        if node.type == "for_in_statement" and any(child.type == "var" for child in node.children):
            yield from _pattern_names(node.child_by_field_name("left"))
        pending.extend(node.named_children)


def module_bindings(tree):
    bindings = set(_hoisted_vars(tree))
    for statement in tree.named_children:
        if statement.type == "import_statement":
            bindings.update(_import_names(statement))
            continue
        if statement.type == "export_statement":
            statement = statement.child_by_field_name("declaration")
            if statement is None:
                continue
        if statement.type == "lexical_declaration":
            bindings.update(_variable_names(statement))
        elif statement.type in _FUNCTIONS or statement.type in _CLASSES:
            if name := statement.child_by_field_name("name"):
                bindings.add(_identifier(name))
    return bindings
