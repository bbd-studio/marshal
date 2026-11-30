"""Select observed Vite pending-request behavior for changed module walks."""

import json
from pathlib import PurePosixPath
import re

from marshal_core.review_js_source import brace_body, mask_noncode, source_line


_ID = r"[A-Za-z_$][\w$]*"
_VITE_TYPES = re.compile(
    r'^import[ \t]+type[ \t]+\{(?P<imports>[^}\n]+)\}[ \t]+from[ \t]+["\']vite["\']',
    re.MULTILINE,
)
_ENV = re.compile(rf"^(?:DevEnvironment)(?:\s+as\s+(?P<alias>{_ID}))?$")
_FUNCTION = re.compile(
    rf"^(?:export[ \t]+)?async[ \t]+function[ \t]+(?P<name>{_ID})\((?P<parameters>.{{0,400}}?)\)"
    r"[ \t]*:[ \t]*Promise<[^>\n]+>[ \t]*\{",
    re.MULTILINE | re.DOTALL,
)
_LOOP = re.compile(rf"\bfor[ \t]*\([ \t]*const[ \t]+(?P<item>{_ID})[ \t]+of[ \t]+{_ID}\.importedModules\)\s*\{{")
_VERSION = "7.3.1"
_OBSERVED = {
    "version": _VERSION,
    "collector_waits_for_own_pending_transform": {"completed": 0, "requested": 2},
    "two_requests_share_pending_leaf_without_cycle": {"completed": 2, "loads": 1},
}


def _dependency(path, read):
    for parent in PurePosixPath(path).parents:
        manifest = str(parent / "package.json")
        raw = "".join(read("head", manifest))
        if not raw:
            continue
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if not isinstance(document, dict):
            return None
        for section in ("dependencies", "devDependencies", "peerDependencies"):
            entries = document.get(section)
            if isinstance(entries, dict) and entries.get("vite") in (_VERSION, "^" + _VERSION, "~" + _VERSION):
                return manifest, entries["vite"]
        return None
    return None


def _environment_type(source, masked):
    for declaration in _VITE_TYPES.finditer(source):
        if not masked.startswith("import", declaration.start()):
            continue
        for entry in declaration["imports"].split(","):
            if match := _ENV.fullmatch(entry.strip()):
                return match["alias"] or "DevEnvironment"
    return None


def _matches(source, masked, environment, changed):
    for function in _FUNCTION.finditer(masked):
        typed = re.search(
            rf"(?:^|,)\s*(?P<env>{_ID})\s*:\s*{re.escape(environment)}\s*(?:,|$)",
            function["parameters"],
        )
        if typed is None:
            continue
        body = brace_body(masked, function.end())
        env = re.escape(typed["env"])
        if re.search(rf"\b(?:const|let|var|function|class)[ \t]+{env}\b|\b{env}[ \t]*=(?!=|>)", body):
            continue
        for loop in _LOOP.finditer(body):
            loop_body = brace_body(body, loop.end())
            item = re.escape(loop["item"])
            fetched = re.search(rf"\bawait\s+{env}\.fetchModule\(\s*{item}\.id\s*\)", loop_body)
            recursed = re.search(rf"\bawait\s+{re.escape(function['name'])}\(\s*{env}\s*,\s*{item}\s*[,)]", loop_body)
            if fetched is None or recursed is None:
                continue
            offset = function.end() + loop.end()
            fetch_line = source_line(source, offset + fetched.start())
            recursive_line = source_line(source, offset + recursed.start())
            if changed.intersection((fetch_line, recursive_line)):
                yield {"function": function["name"], "fetch_line": fetch_line, "recursive_line": recursive_line}


def vite_pending_observations(locations, read):
    rows = []
    for path, index in locations.items():
        if not path.endswith((".ts", ".tsx", ".mts")):
            continue
        changed = {line for line, status in index.items() if status == "changed_line"}
        source = "".join(read("head", path))
        if not changed or "fetchModule" not in source:
            continue
        masked = mask_noncode(source)
        environment = _environment_type(source, masked)
        dependency = _dependency(path, read) if environment else None
        if dependency is None:
            continue
        manifest, declared = dependency
        for row in _matches(source, masked, environment, changed):
            rows.append({"path": path, **row, "manifest": manifest, "declared_vite": declared})
            if len(rows) == 3:
                return rows
    return rows


def vite_pending_guidance(rows):
    return (
        "Independent Vite runner observations for the tested version. fetchModule can reuse an "
        "active transform for the same module ID. A shared pending leaf can complete normally. "
        "Trace whether an active transform reaches itself through the graph walk, including how "
        "collector modules are selected or excluded.\n"
        + json.dumps({"locations": rows, "runtime_control": _OBSERVED}, ensure_ascii=False)
    )
