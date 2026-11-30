"""Read compact PHP trait method and composition evidence from pinned snapshots."""

import json
import re


_NON_CODE = re.compile(r"""/\*.*?\*/|//[^\n]*|\#(?!\[)[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""", re.DOTALL)
_NAMESPACE = re.compile(r"(?m)^namespace\s+([\w\\]+);")
_TRAIT = re.compile(r"(?m)^trait\s+(\w+)\s*\{")
_METHOD = re.compile(r"\s*((?:(?:public|protected|private|static|final|abstract)\s+)*)function\s+&?(\w+)\s*\(")
_USE = re.compile(r"\s*use\s+([\w, \t]+);\s*$")


def masked_php_source(source):
    return _NON_CODE.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), source)


def _declaration(source):
    code = masked_php_source(source)
    matches = list(_TRAIT.finditer(code))
    if len(matches) != 1 or "<<<" in code:
        return None
    trait = matches[0]
    namespace = _NAMESPACE.search(code, 0, trait.start())
    name = f"{namespace[1]}\\{trait[1]}" if namespace else trait[1]
    methods, uses = {}, {}
    depth = 1
    first_line = code.count("\n", 0, trait.end()) + 1
    for line, body in enumerate(code[trait.end():].splitlines(), first_line):
        if depth == 1:
            if (method := _METHOD.match(body)) and "abstract" not in method[1].split():
                methods[method[2].lower()] = (method[2], line)
            if nested := _USE.fullmatch(body):
                uses.update({part.strip(): line for part in nested[1].split(",") if part.strip()})
        depth += body.count("{") - body.count("}")
        if depth < 1:
            break
    return name, methods, uses


def _changed_methods(locations, read):
    for file, index in locations.items():
        if not file.endswith(".php"):
            continue
        head = _declaration("".join(read("head", file)))
        if head is None:
            continue
        base = _declaration("".join(read("base", file)))
        name, methods, _ = head
        previous = base[1] if base is not None and base[0] == name else {}
        for normalized, (method, line) in methods.items():
            if index.get(line) == "changed_line" and normalized not in previous:
                yield {"file": file, "line": line, "trait": name, "method": method}


def _dependency_declarations(checkout, revision, match):
    from marshal_core.review_evidence import _git

    raw = _git(checkout, "grep", "-l", "-z", "-I", "-i", "-E", "-e", match, revision, "--", "*.php",
               allow_no_match=True)
    paths = [entry.removeprefix(f"{revision}:") for entry in raw.split("\0") if entry]
    if len(paths) > 16:
        return
    for path in paths:
        target = f"{revision}:{path}"
        if int(_git(checkout, "cat-file", "-s", target)) > 1_048_576:
            continue
        try:
            trait = _declaration(_git(checkout, "show", target))
        except UnicodeDecodeError:
            continue
        if trait is not None:
            yield path, trait


def php_trait_observations(locations, read, dependencies):
    """Find names shared by newly changed traits and a supplied dependency snapshot."""
    from marshal_core.review_git_dependencies import dependency_commit, dependency_tags

    methods = list(_changed_methods(locations, read))[:12]
    if not methods:
        return []
    observations = []
    for alias, checkout in sorted(dependencies.items()):
        for tag in dependency_tags(checkout)[:2]:
            revision = dependency_commit(checkout, tag)
            if revision is None:
                continue
            for own in methods:
                method = own["method"].lower()
                pattern = rf"function[[:space:]]+&?{re.escape(method)}[[:space:]]*\("
                for path, (trait, declarations, _) in _dependency_declarations(checkout, revision, pattern):
                    if method not in declarations or trait == own["trait"]:
                        continue
                    namespace, _, short = trait.rpartition("\\")
                    use_pattern = rf"use[[:space:]]+([^;]*,[[:space:]]*)?{re.escape(short)}[[:space:]]*[,;]"
                    importers = [
                        {"file": importer_path, "line": uses[short], "trait": importer}
                        for importer_path, (importer, local_methods, uses) in _dependency_declarations(
                            checkout, revision, use_pattern)
                        if importer != trait and importer.rpartition("\\")[0] == namespace and short in uses
                        and method not in local_methods
                    ][:4]
                    observations.append({
                        **own, "dependency": alias, "tag": tag, "revision": revision,
                        "declaration": {"file": path, "line": declarations[method][1], "trait": trait},
                        "importing_traits": importers,
                    })
                    if len(observations) == 4:
                        return observations
    return observations


def php_trait_guidance(rows):
    return (
        "Pinned PHP trait method declarations in a supplied dependency. Check which traits a model "
        "actually composes and whether it resolves the duplicate method explicitly. The version shown "
        "identifies the supplied snapshot.\n" + json.dumps(rows, separators=(",", ":"))
    )
