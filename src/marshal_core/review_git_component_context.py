"""Resolve local definitions for component calls touched by a TypeScript patch."""

from heapq import heapify, heappop, heappush
import json
from pathlib import PurePosixPath
from posixpath import normpath
import re


_NAMED_IMPORT = re.compile(r'^\s*import\s*\{([^{}]+)\}\s*from\s*["\']([^"\']+)["\']', re.M)
_REEXPORT = re.compile(r'^\s*export\s+(\*|\{[^{}]+\})\s*from\s*["\']([^"\']+)["\']', re.M)
_LOCAL_EXPORT = re.compile(r"^\s*export\s*\{([^{}]+)\}(?![ \t]*from\b)", re.M)
_TAG = re.compile(r"<([A-Z][\w$]*)\b[^<>]{0,800}>")
_AS_CHILD = re.compile(r"\s+asChild(?:=\{true\}|(?=\s|/?>))(?!\s*=)")
_NATIVE_CHILD = re.compile(r"\s*<([a-z][a-z0-9-]*)\b")
_BINDING = re.compile(r"([\w$]+)(?:\s+as\s+([\w$]+))?")
_JSON_STRING = r'"(?:\\.|[^"\\])*"'
_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx")


def _bindings(text):
    for item in text.split(","):
        if match := _BINDING.fullmatch(item.strip()):
            original, alias = match.groups()
            yield original, alias or original


def _config(text):
    text = re.sub(_JSON_STRING + r"|//[^\r\n]*|/\*[\s\S]*?\*/",
                  lambda match: match[0] if match[0].startswith('"') else " ", text)
    text = re.sub(_JSON_STRING + r"|,(?=\s*[}\]])",
                  lambda match: match[0] if match[0].startswith('"') else "", text)
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    options = data.get("compilerOptions") if isinstance(data, dict) else None
    return options if isinstance(options, dict) else {}


def _modules(owner, specifier, paths, read):
    folder = PurePosixPath(owner).parent
    if specifier.startswith(("./", "../")):
        roots = [folder / specifier]
    else:
        roots = []
        for directory in (folder, *folder.parents):
            configs = [str(directory / name) for name in ("tsconfig.json", "tsconfig.app.json")]
            for config in configs:
                if config not in paths:
                    continue
                options = _config("".join(read(config)))
                aliases = options.get("paths")
                base = options.get("baseUrl", ".")
                if not isinstance(aliases, dict) or not isinstance(base, str):
                    continue
                for alias, values in aliases.items():
                    prefix = alias.removesuffix("*")
                    if not isinstance(values, list):
                        continue
                    if alias == specifier or (alias.endswith("/*") and specifier.startswith(prefix)):
                        roots.extend(directory / base / value.replace("*", specifier[len(prefix):])
                                     for value in values[:4] if isinstance(value, str))
            if roots:
                break
    for root in roots:
        path = normpath(str(root))
        candidates = (path, *(path + ext for ext in _EXTENSIONS),
                      *(path + "/index" + ext for ext in _EXTENSIONS))
        if match := next((candidate for candidate in candidates if candidate in paths
                          and candidate.endswith(_EXTENSIONS)), None):
            yield match


def _definition(owner, module, symbol, paths, read):
    queue = [(0, 0, path, symbol) for path in _modules(owner, module, paths, read)]
    heapify(queue)
    seen = set()
    while queue and len(seen) < 40:
        _, depth, path, name = heappop(queue)
        if (path, name) in seen:
            continue
        seen.add((path, name))
        text = "".join(read(path))
        local_exports = dict((alias, original) for block in _LOCAL_EXPORT.findall(text)
                             for original, alias in _bindings(block))
        local = local_exports.get(name)
        prefix = r"(?:export\s+)?" if local else r"export\s+"
        pattern = r"^\s*" + prefix + r"(?:async\s+)?(?:function|const|class)\s+"
        pattern += re.escape(local or name) + r"(?![\w$])"
        if match := re.search(pattern, text, flags=re.M):
            return path, text.count("\n", 0, match.end()) + 1
        if depth >= 5:
            continue
        for exported, target in _REEXPORT.findall(text):
            original = name if exported == "*" else next(
                (original for original, alias in _bindings(exported[1:-1]) if alias == name), None,
            )
            if original:
                stem = PurePosixPath(target).stem.casefold()
                priority = 2 if exported != "*" else int(name.casefold().startswith(stem))
                for resolved in _modules(path, target, paths, read):
                    heappush(queue, (-priority, depth + 1, resolved, original))
    return None


def changed_components(locations, paths, read):
    """Yield bounded definition anchors for local named imports used by changed JSX tags."""
    limit = 8
    attempted = 0
    for path, index in locations.items():
        if not path.endswith((".tsx", ".jsx")):
            continue
        changed = {line for line, state in index.items() if state == "changed_line"}
        if not changed:
            continue
        text = "".join(read(path))
        imports = {alias: (symbol, module) for names, module in _NAMED_IMPORT.findall(text)
                   for symbol, alias in _bindings(names)}
        seen = set()
        for match in _TAG.finditer(text):
            name = match[1]
            if name in seen or name not in imports:
                continue
            start = text.count("\n", 0, match.start()) + 1
            end = start + match[0].count("\n")
            child = _NATIVE_CHILD.match(text, match.end()) if _AS_CHILD.search(match[0]) else None
            if child is not None:
                end += child[0].count("\n")
            if changed.isdisjoint(range(start, end + 1)):
                continue
            seen.add(name)
            attempted += 1
            symbol, module = imports[name]
            if source := _definition(path, module, symbol, paths, read):
                row = {"file": path, "line": start, "component": name,
                       "definition": source[0], "definition_line": source[1]}
                if child is not None:
                    row["delegated_element"] = child[1]
                yield row
            if attempted >= limit * 2:
                return
