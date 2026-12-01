"""Retrieve fixed source for changed declarative value-validation options."""

from functools import lru_cache
import json
from pathlib import PurePosixPath
import re

from marshal_core.review_js_dependencies import _text, _tree


_VALIDATION_OPTION = re.compile(r"(?:validate|coerce|parse|normalize|convert)[A-Z_]\w*\Z")
_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*\Z", re.ASCII)
_SOURCE_SUFFIXES = {".js", ".ts", ".tsx", ".mts", ".mjs"}


def _walk(root):
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.named_children))


def _related_option_readers(root, option):
    """Include other functions in the same runtime module that read the option."""
    readers = {}
    for node in _walk(root):
        if node.type != "member_expression" or _text(node.child_by_field_name("property")) != option:
            continue
        scope = node.parent
        while scope is not None and scope.type not in {"variable_declarator", "function_declaration", "method_definition"}:
            scope = scope.parent
        if scope is None:
            continue
        if scope.type == "variable_declarator":
            value = scope.child_by_field_name("value")
            if value is None or value.type not in {"arrow_function", "function_expression"}:
                continue
        source = _text(scope)
        if len(source) <= 3_200:
            readers.setdefault(scope.start_point.row + 1, source)
    return [{"line": line, "source": source} for line, source in list(readers.items())[:2]]


def js_value_contracts(locations, read, head, git):
    """Treat matching declarations as leads about the effective runtime value."""
    @lru_cache(maxsize=32)
    def source(path):
        try:
            lines = read("head", path)
            root = _tree(path, "".join(lines)) if lines else None
        except (UnicodeDecodeError, ValueError):
            return None, []
        return root, lines

    def filenames(pattern, *, fixed=False, limit=24):
        result = git("-c", "grep.threads=1", "grep", "-l", "-z", "-I",
                     "-F" if fixed else "-E", "-e", pattern, head, "--",
                     *(f"*{suffix}" for suffix in sorted(_SOURCE_SUFFIXES)), allow_no_match=True)
        paths = [item.removeprefix(head + ":") for item in result.split("\0") if item and not re.search(
            r"(^|[/._-])(fixtures?|tests?|specs?|templates?|examples?|__tests__)([/._-]|$)", item,
        )]
        return sorted(paths, key=lambda path: (
            not bool(re.search(r"validat|parse|convert|schema|coerc|normaliz", PurePosixPath(path).name, re.I)),
            path.count("/"), path,
        ))[:limit]

    options = {}
    for path, changed in locations.items():
        if PurePosixPath(path).suffix not in _SOURCE_SUFFIXES or not changed:
            continue
        root, _ = source(path)
        if root is None:
            continue
        for node in _walk(root):
            line = node.start_point.row + 1
            if node.type != "pair" or line not in changed:
                continue
            key = _text(node.child_by_field_name("key"))
            value = node.child_by_field_name("value")
            if _VALIDATION_OPTION.fullmatch(key) and value is not None and value.type == "string":
                label = _text(value)[1:-1]
                if _IDENTIFIER.fullmatch(label):
                    options.setdefault(key, set()).add(label)
    rows = []
    for option, labels in list(options.items())[:3]:
        for path in filenames("." + option, fixed=True, limit=10):
            root, _ = source(path)
            if root is None:
                continue
            for call in _walk(root):
                if call.type != "call_expression":
                    continue
                args = call.child_by_field_name("arguments")
                function = _text(call.child_by_field_name("function")).rsplit(".", 1)[-1]
                if (args is None or not _IDENTIFIER.fullmatch(function)
                        or not re.search(rf"\.{re.escape(option)}\b", _text(args))
                        or len(_text(call)) > 1300):
                    continue
                branches = []
                for linked in filenames(rf"function[[:space:]]+{re.escape(function)}[[:space:]<(]", limit=4):
                    linked_root, _ = source(linked)
                    if linked_root is None:
                        continue
                    for node in _walk(linked_root):
                        if node.type != "function_declaration" or _text(node.child_by_field_name("name")) != function:
                            continue
                        for branch in _walk(node):
                            value = branch.child_by_field_name("value")
                            if (branch.type == "switch_case" and value is not None
                                    and _text(value)[1:-1] in labels and len(_text(branch)) <= 1250):
                                branches.append({"path": linked, "line": branch.start_point.row + 1,
                                                 "source": _text(branch)})
                if branches:
                    related = _related_option_readers(root, option)
                    rows.append({"path": path, "line": call.start_point.row + 1, "option": option,
                                 "call": _text(call), "matching_implementation_branches": branches[:4],
                                 **({"related_option_readers": related} if related else {})})
                    if len(rows) >= 2:
                        return rows
    return rows


def render_js_value_contracts(rows):
    return (
        "Changed declarations select a value-validation or conversion option. Fixed source below "
        "shows one or more call sites and matching implementation branches. Verify that the application "
        "path reaches this implementation. For collection inputs, check how the validator iterates each "
        "element before deciding a nested value is untouched. Follow the runtime value and the returned representation; "
        "a static cast or an option name alone does not prove the input is rejected or passed through.\n"
        + json.dumps(rows, ensure_ascii=False)
    ) if rows else ""
