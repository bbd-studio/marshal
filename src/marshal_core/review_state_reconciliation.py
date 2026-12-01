"""Retrieve pinned evidence when database reconciliation can leave local state stale."""

from functools import lru_cache
import json
from pathlib import PurePosixPath
import re

from marshal_core.review_async_state import _arguments, _call, _direct_calls, _line, _nodes, _scope, _test_file
from marshal_core.review_js_dependencies import _text, _tree
from marshal_core.review_patch_units import file_sections, patch_file_paths, review_input


_LOCK = re.compile(r"lock|transaction|exclusive", re.I)
_DELETE = re.compile(r"^(?:delete|remove|purge|prune)", re.I)
_REFRESH = re.compile(r"^(?:sync|reconcile|refresh|reload|invalidate)", re.I)
_SUFFIXES = (".ts", ".tsx", ".mts")
_GUIDANCE = (
    "Compare durable records with process-local state by the actual persistent key. For synchronization "
    "after a lock, distinguish all keys that can exist in local memory from desired keys and keys removed "
    "by this transaction. Verify the initial load and whether another process can change the store before "
    "this instance obtains the lock. For conflict-ignoring writes, trace how the identity is computed, "
    "which fields can change, and what deletion or recreation actually retains. Require a concrete "
    "ordinary functional consequence, a supported lifecycle, and an actual gap in the shown code. "
    "Cross-file lexical matches are leads, not proof of dispatch."
)


def _enclosing_class(node):
    while node is not None and node.type != "class_declaration":
        node = node.parent
    return _text(node.child_by_field_name("name")) if node is not None else ""


def _declaration_name(node):
    name = _text(node.child_by_field_name("name"))
    return name if re.fullmatch(r"[A-Za-z_$][\w$]*", name) else ""


def reconciliation_observations(locations, read, head, git):
    """Attach bounded call sites for locked deletions and insert-on-conflict-do-nothing."""
    @lru_cache(maxsize=36)
    def parse(path):
        try:
            text = "".join(read("head", path))
            return _tree(path, text) if text and len(text) <= 350_000 else None
        except (ValueError, UnicodeDecodeError):
            return None

    @lru_cache(maxsize=12)
    def lookup(symbol):
        raw = git("-c", "grep.threads=1", "grep", "-l", "-z", "-I", "-w", "-F", "-e",
                  symbol, head, "--", "*.ts", "*.tsx", "*.mts", allow_no_match=True)
        filenames = [item.removeprefix(head + ":") for item in raw.split("\0") if item and not _test_file(item)]
        return sorted(filenames, key=lambda item: (item.count("/"), item))[:12]

    def location(path, node, role):
        source = _text(node)
        return {"path": path, "line": _line(node), "role": role,
                "source": source[:5000], "truncated": len(source) > 5000}

    def usage(symbol, initial_path, *, class_binding=False):
        rows = []
        for candidate in lookup(symbol):
            root = parse(candidate)
            if candidate == initial_path or root is None:
                continue
            for node in _nodes(root):
                if node.type != "call_expression":
                    continue
                if class_binding:
                    if not any(_text(arg) == symbol for arg in _arguments(node)):
                        continue
                elif _call(node) != symbol:
                    continue
                scope = _scope(node)
                if scope is not None and len(_text(scope)) <= 5000:
                    rows.append(location(candidate, scope, "caller source"))
                    break
            if len(rows) >= 3:
                break
        return rows

    def named_scopes(symbol, initial_path):
        rows = []
        for candidate in lookup(symbol):
            root = parse(candidate)
            if candidate == initial_path or root is None:
                continue
            for node in _nodes(root):
                if node.type in {"method_definition", "function_declaration"} and _declaration_name(node) == symbol:
                    rows.append(location(candidate, node, "callee source"))
                    if len(rows) == 2:
                        return rows
        return rows

    def lifecycle_callers(method, path):
        first = usage(method, path)
        for item in first[:1]:
            enclosing = next((node for node in _nodes(parse(item["path"]))
                              if _line(node) == item["line"] and node.type in {
                                  "method_definition", "function_declaration",
                              }), None)
            if enclosing is None or not (name := _declaration_name(enclosing)):
                continue
            callers = usage(name, item["path"])
            for caller in callers[:2]:
                first.append(caller)
                for node in _nodes(parse(caller["path"])):
                    if (node.type == "method_definition" and _line(node) in locations.get(caller["path"], {})
                            and _DELETE.match(_declaration_name(node)) and len(_text(node)) <= 2000):
                        first.append(location(caller["path"], node, "related deletion path"))
                        break
        return first

    observations = []
    for path, changes in locations.items():
        if not path.endswith(_SUFFIXES) or _test_file(path):
            continue
        root = parse(path)
        if root is None:
            continue
        seen = set()
        for call in _nodes(root):
            if call.type != "call_expression" or changes.get(_line(call)) != "changed_line":
                continue
            scope = _scope(call)
            if scope is None or _line(scope) in seen:
                continue
            symbol = _call(call)
            if _LOCK.search(symbol):
                callbacks = [arg for arg in _arguments(call) if arg.type in {"arrow_function", "function_expression"}]
                deleted = [item for callback in callbacks for item in _direct_calls(callback) if _DELETE.match(_call(item))]
                refreshed = [item for item in _direct_calls(scope) if item.start_byte >= call.end_byte
                             and _REFRESH.match(_call(item))]
                if not deleted or not refreshed:
                    continue
                evidence = [location(path, call, "locked persistent mutation"),
                            *(location(path, item, "refresh after lock") for item in refreshed[:2])]
                evidence.extend(named_scopes(_call(refreshed[0]), path))
                if klass := _enclosing_class(scope):
                    evidence.extend(usage(klass, path, class_binding=True))
                kind = "locked deletion followed by refresh"
            elif symbol == "orIgnore" and re.search(r"\.insert\s*\(", _text(call)):
                evidence = [location(path, scope, "conflict-ignoring insert")]
                if method := _declaration_name(scope):
                    evidence.extend(lifecycle_callers(method, path))
                kind = "insert that retains conflicting records"
            else:
                continue
            seen.add(_line(scope))
            observations.append({"path": path, "line": _line(call), "kind": kind, "evidence": evidence})
            if len(observations) >= 4:
                return observations
    return observations


def render_reconciliation(rows):
    return _GUIDANCE + "\n" + json.dumps(rows, ensure_ascii=False) if rows else ""


def reconciliation_input(patch, rows, max_input_chars):
    selected = {row["path"] for row in rows}
    selected.update(item["path"] for row in rows for item in row["evidence"])
    focus = "".join(section for section in file_sections(patch) if selected & patch_file_paths(section))
    if not focus:
        return None
    request = review_input(focus, render_reconciliation(rows))
    return request if len(request) <= max_input_chars else None
