"""Trace a typed Promise argument through a Set registration and cleanup."""

import json
import posixpath
import re

from marshal_core.review_js_source import brace_body as _body, mask_noncode as _masked, source_line as _line


_NAME = r"[A-Za-z_$][A-Za-z_0-9$]*"
_JS_FILES = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".mts", ".cjs", ".cts")
_CLASS = re.compile(rf"^(?:export[ \t]+(?:default[ \t]+)?)?class[ \t]+(?P<name>{_NAME})[ \t]*\{{", re.MULTILINE)
_SET = re.compile(
    rf"^[ \t]*(?:(?:private|protected|public|readonly)[ \t]+)*(?P<field>{_NAME})(?:[ \t]*:[^\n=]+)?"
    r"[ \t]*=[ \t]*new[ \t]+Set(?:<[^\n()]+>)?[ \t]*\(",
    re.MULTILINE,
)
_METHOD = re.compile(
    rf"^[ \t]*(?:(?:private|protected|public|readonly|async)[ \t]+)*(?P<name>{_NAME})[ \t]*(?:=[ \t]*)?"
    rf"\([ \t]*(?P<arg>{_NAME})[ \t]*:[ \t]*Promise(?:<[^>\n]+>)?[ \t]*\)[^\n{{]*\{{",
    re.MULTILINE,
)
_IMPORT = re.compile(
    rf'^import[ \t]+\{{[ \t]*(?P<name>{_NAME})(?:[ \t]+as[ \t]+(?P<alias>{_NAME}))?[ \t]*\}}'
    r'[ \t]+from[ \t]+["\'](?P<source>\.{1,2}/[^"\'\n]+)["\']', re.MULTILINE,
)
_DELEGATE = re.compile(rf"\bthis\.(?P<field>{_NAME})[ \t]*=[ \t]*new[ \t]+(?P<name>{_NAME})\(")
_BUILTIN_SHADOW = re.compile(
    r"\b(?:const|let|var|class|function|type|interface)[ \t]+(?:Set|Promise)\b"
    r"|\bimport[^\n]*\b(?:Set|Promise)\b",
)
_EXAMPLE = {
    "runtime": "Node v22.11.0",
    "promise_then_returns_original": False,
    "deleting_original_from_set_of_continuation": False,
    "deleting_stored_original": True,
}


def _classes(source):
    return {m["name"]: (m.end(), _body(source, m.end())) for m in _CLASS.finditer(source)}


def _flows(source, path, classes, masked):
    if _BUILTIN_SHADOW.search(masked):
        return
    for owner, (offset, body) in classes.items():
        fields = {field["field"] for field in _SET.finditer(body)}
        for method in _METHOD.finditer(body):
            argument = re.escape(method["arg"])
            method_body = _body(body, method.end())
            if re.search(rf"\b{argument}[ \t]*(?::?=)(?!=|>)", method_body):
                continue
            for field in sorted(fields):
                reference = "this\\." + re.escape(field)
                added = re.search(
                    rf"\b{reference}\.add\(\s*{argument}\.then\(\s*(?P<cleanup>{_NAME})[ \t]*,",
                    method_body,
                )
                if added is None:
                    continue
                cleanup = re.escape(added["cleanup"])
                removed = re.search(
                    rf"\bconst[ \t]+{cleanup}[ \t]*=[ \t]*\(\)[ \t]*=>[ \t]*\{{\s*"
                    rf"(?P<delete>{reference}\.delete\({argument}\))\s*;?\s*\}}",
                    method_body[:added.start()],
                )
                if removed is not None and all(
                    prefix.count("{") == prefix.count("}")
                    for prefix in (method_body[:removed.start()], method_body[:added.start()])
                ):
                    yield {
                        "implementation_path": path, "class": owner, "method": method["name"], "set": field,
                        "add_line": _line(source, offset + method.end() + added.start()),
                        "delete_line": _line(source, offset + method.end() + removed.start("delete")),
                        "added": f"{method['arg']}.then(...)",
                        "deleted": method["arg"],
                    }


def _relative_module(path, name, read):
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
    if joined.startswith(("/", "../")):
        return None
    candidates = [joined] if joined.endswith(_JS_FILES) else [joined + ext for ext in _JS_FILES]
    sources = [(candidate, "".join(read("head", candidate))) for candidate in candidates]
    present = [(candidate, text) for candidate, text in sources if text]
    return present[0] if len(present) == 1 else None


def _activated_flows(path, source, masked, changed, read):
    for imported in _IMPORT.finditer(source):
        if not masked.startswith("import", imported.start()):
            continue
        name = re.escape(imported["alias"] or imported["name"])
        if re.search(rf"\b(?:const|let|var|class|function)[ \t]+{name}\b", masked):
            continue
        constructor = re.compile(rf"\bconst[ \t]+(?P<var>{_NAME})[ \t]*=[ \t]*new[ \t]+{name}\(")
        for activation in constructor.finditer(masked):
            line = _line(source, activation.start())
            if line not in changed:
                continue
            module = _relative_module(path, imported["source"], read)
            if module is None:
                continue
            implementation, text = module
            masked_module = _masked(text)
            classes = _classes(masked_module)
            wrapper_offset, wrapper_body = classes.get(imported["name"], (0, ""))
            for row in _flows(text, implementation, classes, masked_module):
                target = row["class"]
                method = re.escape(row["method"])
                delegate = None
                if target != imported["name"]:
                    delegate = next((match for match in _DELEGATE.finditer(wrapper_body) if match["name"] == target
                                     and re.search(rf"\bthis\.{re.escape(match['field'])}\.{method}\(", wrapper_body)),
                                    None)
                    if delegate is None:
                        continue
                receiver = re.escape(activation["var"])
                tail = _body(masked[activation.end():activation.end() + 800], 0)
                if not re.search(rf"\b{receiver}\.{method}\b", tail):
                    continue
                row.update(path=path, activation_line=line, constructor=imported["name"])
                if delegate is not None:
                    row["delegate_line"] = _line(text, wrapper_offset + delegate.start())
                yield row


def js_promise_identity_observations(locations, read):
    """Return changed local registrations and newly exposed imported classes."""
    rows = []
    for path, index in locations.items():
        if not path.endswith(_JS_FILES):
            continue
        changed = {line for line, status in index.items() if status == "changed_line"}
        if not changed:
            continue
        source = "".join(read("head", path))
        masked = _masked(source)
        for row in _flows(source, path, _classes(masked), masked):
            if changed.intersection((row["add_line"], row["delete_line"])):
                rows.append({"path": path, **row})
        rows.extend(_activated_flows(path, source, masked, changed, read))
        if len(rows) >= 3:
            return rows[:3]
    return rows


def js_promise_identity_guidance(rows):
    return (
        "JavaScript Promise and Set identity observations. A built-in Promise's then() returns a "
        "different Promise. Set.delete requires the identity stored by add. Trace the actual "
        "registration and cleanup through the indicated caller before attributing retention.\n"
        + json.dumps({"locations": rows, "standalone": _EXAMPLE}, ensure_ascii=False)
    )
