"""Find Go calls that pass the address of a value field copied out of a map."""

import json
import re


_NAME = r"[A-Za-z_][A-Za-z_0-9]*"
_IGNORED = re.compile(r'`[^`]*`|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*.*?\*/', re.DOTALL)
_STRUCT = re.compile(rf"^type[ \t]+(?P<name>{_NAME})[ \t]+struct[ \t]+\{{\n(?P<body>.*?)^\}}", re.MULTILINE | re.DOTALL)
_FIELD = re.compile(rf"^[ \t]*(?P<name>{_NAME})[ \t]+(?P<type>{_NAME})[ \t]*$", re.MULTILINE)
_MAP = re.compile(rf"^[ \t]*(?P<name>{_NAME})[ \t]+map\[[^\]\n]+\](?P<type>{_NAME})[ \t]*$", re.MULTILINE)
_METHOD = re.compile(
    rf"^func[ \t]+\((?P<receiver>{_NAME})[ \t]+\*?(?P<owner>{_NAME})\)[ \t]+"
    rf"(?P<name>{_NAME})\([^\n]*\{{\n(?P<body>.*?)^\}}", re.MULTILINE | re.DOTALL,
)
_LOOKUP = re.compile(
    rf"^[ \t]*(?P<local>{_NAME})(?:[ \t]*,[ \t]*{_NAME})?[ \t]*:=[ \t]*"
    rf"(?P<receiver>{_NAME})\.(?P<map>{_NAME})\[(?P<key>[^\]\n]+)\][ \t]*$", re.MULTILINE,
)
_EXAMPLE = {
    "runtime": "go1.25.1",
    "value_map_nested_field_after_local_mutation": 0,
    "value_map_nested_field_after_explicit_writeback": 7,
    "pointer_map_nested_field_after_mutation": 7,
}


def _masked(source):
    return _IGNORED.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), source)


def _line_at(source, offset):
    return source.count("\n", 0, offset) + 1


def _assignment_of(name):
    literal = re.escape(name)
    return re.compile(rf"\b(?:var[ \t]+{literal}\b|{literal}(?:[ \t]*,[ \t]*{_NAME})?[ \t]*(?::?=)(?!=))")


def _argument_flows(method, structs):
    maps = {match["name"]: match["type"] for match in _MAP.finditer(structs[method["owner"]]["body"])}
    for lookup in _LOOKUP.finditer(method["body"]):
        element = maps.get(lookup["map"])
        previous = method["body"][:lookup.start()]
        if (lookup["receiver"] != method["receiver"] or element not in structs
                or previous.count("{") != previous.count("}")
                or _assignment_of(method["receiver"]).search(previous)):
            continue
        fields = {match["name"]: match["type"] for match in _FIELD.finditer(structs[element]["body"])}
        local = re.escape(lookup["local"])
        argument = re.compile(rf"[(,][ \t]*&{local}\.(?P<field>{_NAME})[ \t]*[,)]")
        tail = method["body"][lookup.end():]
        if (address := argument.search(tail)) is None or _assignment_of(lookup["local"]).search(tail[:address.start()]):
            continue
        field_type = fields.get(address["field"])
        if field_type in structs:
            yield lookup, lookup.end() + address.start(), element, address["field"], field_type


def _key_text(source, method, match):
    start, end = match.span("key")
    offset = method.start("body")
    return source[offset + start:offset + end].strip()


def _writeback(source, method, lookup, after):
    receiver = re.escape(lookup["receiver"])
    field = re.escape(lookup["map"])
    local = lookup["local"]
    assignment = re.compile(
        rf"^[ \t]*{receiver}\.{field}\[(?P<key>[^\]\n]+)\][ \t]*=[ \t]*{re.escape(local)}[ \t]*$",
        re.MULTILINE,
    )
    key = _key_text(source, method, lookup)
    body = method["body"]
    for match in assignment.finditer(body, after):
        if _assignment_of(local).search(body[after:match.start()]):
            break
        if _key_text(source, method, match) == key:
            return _line_at(source, method.start("body") + match.start())
    return None


def _source_flows(source, path):
    lines = source.splitlines()
    masked = _masked(source)
    structs = {match["name"]: match for match in _STRUCT.finditer(masked)}
    for method in _METHOD.finditer(masked):
        if method["owner"] not in structs:
            continue
        for lookup, offset, element, field, field_type in _argument_flows(method, structs):
            body_offset = method.start("body")
            lookup_line = _line_at(source, body_offset + lookup.start())
            call_line = _line_at(source, body_offset + offset)
            anchor = {_line_at(source, match.start()) + line for match in (structs[element], structs[field_type])
                      for line in range(match[0].count("\n") + 1)}
            anchor.update((lookup_line, call_line))
            row = {
                "path": path, "function": method["name"],
                "map": lookup["receiver"] + "." + lookup["map"], "map_value_type": element,
                "value_field": field, "field_type": field_type,
                "lookup_line": lookup_line, "lookup": lines[lookup_line - 1].strip(),
                "call_line": call_line, "call": lines[call_line - 1].strip(),
            }
            if writeback := _writeback(source, method, lookup, offset):
                row["writeback"] = {"line": writeback, "assignment": lines[writeback - 1].strip()}
                anchor.add(writeback)
            identity = (method["owner"], method["name"], row["map"], lookup["local"],
                        _key_text(source, method, lookup), field, row["call"])
            yield identity, row, anchor, range(call_line, _line_at(source, method.end()) + 1)


def go_map_state_observations(locations, read, *, deletion_anchors=None):
    """Collect source facts for value maps and named value fields in edited Go files."""
    rows = []
    for path, index in locations.items():
        if not path.endswith(".go"):
            continue
        changed = {line for line, status in index.items() if status == "changed_line"}
        deleted = (deletion_anchors or {}).get(path, ())
        if not (changed or deleted):
            continue
        base_writes = {
            identity: row["writeback"] for identity, row, _, _ in _source_flows("".join(read("base", path)), path)
            if "writeback" in row
        } if deleted else {}
        for identity, row, anchor, tail in _source_flows("".join(read("head", path)), path):
            if "writeback" not in row and identity in base_writes and any(line in tail for line in deleted):
                row["base_writeback"] = base_writes[identity]
            elif changed.isdisjoint(anchor):
                continue
            rows.append(row)
            if len(rows) == 3:
                return rows
    return rows


def go_map_state_guidance(rows):
    writeback = (
        "A recorded writeback is a matching assignment in that revision. "
        "Check its reachability and whether the key still has the same value.\n"
    ) if any("writeback" in row or "base_writeback" in row for row in rows) else ""
    return (
        "Go map value and address facts. A map lookup of a struct value produces a copy. "
        "An address into a value field of that local copy refers to the local field. "
        "Trace any modification through the call and check whether the value is written back.\n"
        + writeback
        + json.dumps({"locations": rows, "standalone_control": _EXAMPLE}, ensure_ascii=False)
    )
