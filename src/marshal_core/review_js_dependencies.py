"""Conservative ESM import checks against exact, locally available npm releases.

Only static source is parsed. Package installation, build scripts and application
modules are never executed. Unknown resolution or export surfaces are coverage gaps.
"""

from functools import lru_cache
from hashlib import sha256
import json
from pathlib import PurePosixPath
import posixpath
import re

from marshal_core.review_api import PinnedImportSite, ReviewSourceExcerpt, VersionedImportCandidate
from marshal_core.review_evidence import _git
from marshal_core.review_yarn_lock import YARN_LOCK_MAX_BYTES, yarn_registry_pin


JS_SUFFIXES = (".js", ".mjs", ".jsx", ".ts", ".mts", ".tsx")
EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z")
MAX_CONSUMER_FILES = 200


def _consumer_paths(checkout, head, paths, changed, package):
    """Apply the parse budget to likely consumers, giving edited files priority."""
    if len(paths) > MAX_CONSUMER_FILES:
        patterns = tuple(pattern for quote in ("'", '"')
                         for pattern in ("-e", f"{quote}{package}{quote}", "-e", f"{quote}{package}/"))
        matches = _git(
            checkout, "grep", "-l", "-z", "-I", "-F", *patterns, head, "--",
            *(f"*{suffix}" for suffix in JS_SUFFIXES), allow_no_match=True,
        )
        paths = paths.intersection(item.removeprefix(f"{head}:") for item in matches.split("\0") if item)
    return sorted(paths, key=lambda path: (path not in changed, path))


def _json(text):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("ambiguous duplicate JSON keys")
            result[key] = value
        return result

    data = json.loads(text, object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("package metadata must be a JSON object")
    return data


def _tree(path, text):
    try:
        from tree_sitter import Language, Parser
        import tree_sitter_javascript
        import tree_sitter_typescript
    except ImportError as error:
        raise ValueError("install Marshal's javascript extra for JS/TS dependency checks") from error
    grammar = (tree_sitter_typescript.language_tsx() if path.endswith(".tsx") else
               tree_sitter_typescript.language_typescript() if path.endswith((".ts", ".mts")) else
               tree_sitter_javascript.language())
    tree = Parser(Language(grammar)).parse(text.encode()).root_node
    if tree.has_error:
        raise ValueError(f"cannot parse JavaScript/TypeScript source: {path}")
    return tree


def _text(node):
    return node.text.decode() if node is not None else ""


def _literal(node):
    if node is None or node.type != "string":
        raise ValueError("a literal module specifier is required")
    value = _text(node)[1:-1]
    if "\\" in value:
        raise ValueError("escaped module specifiers are not supported")
    return value


def _type_only(node):
    return any(child.type == "type" for child in node.children)


def _imports(path, code, package):
    if package not in code:
        return []
    rows = []
    for node in _tree(path, code).named_children:
        if node.type != "import_statement" or _type_only(node):
            continue
        module = _literal(node.child_by_field_name("source"))
        if module != package and not module.startswith(package + "/"):
            continue
        clause = next((child for child in node.named_children if child.type == "import_clause"), None)
        if clause is None:
            continue
        for child in clause.named_children:
            if child.type == "identifier":
                rows.append((module, "default", node.start_point.row + 1))
            elif child.type == "named_imports":
                for specifier in child.named_children:
                    if specifier.type == "import_specifier" and not _type_only(specifier):
                        rows.append((module, _text(specifier.child_by_field_name("name")),
                                     specifier.start_point.row + 1))
    return rows


def _import_anchor(path, code, line, locations):
    for statement in _tree(path, code).named_children:
        if (statement.type == "import_statement"
                and statement.start_point.row + 1 <= line <= statement.end_point.row + 1):
            return next((number for number in range(statement.start_point.row + 1, statement.end_point.row + 2)
                         if locations.get(number) == "changed_line"), None)
    return None


def _ancestors(path):
    parent = PurePosixPath(path).parent
    yield parent
    yield from parent.parents


def _line(code, token):
    offset = code.find(json.dumps(token))
    return code.count("\n", 0, max(0, offset)) + 1


def _matches_declaration(version, declaration):
    if EXACT_VERSION.fullmatch(declaration):
        return version == declaration
    if declaration == "*" and "-" not in version:
        return True
    match = re.fullmatch(r"([~^])(\d+)\.(\d+)\.(\d+)", declaration)
    if match is None or "-" in version:
        raise ValueError("dependency range needs unsupported semver resolution")
    lower = tuple(int(value) for value in match.groups()[1:])
    selected = tuple(int(value) for value in version.split("+", 1)[0].split("."))
    major, minor, patch = lower
    upper = ((major, minor + 1, 0) if match[1] == "~" else
             (major + 1, 0, 0) if major else (0, minor + 1, 0) if minor else (0, 0, patch + 1))
    return lower <= selected < upper


def _pin(path, package, files, read, *, load=None):
    manifest = next((str(parent / "package.json") for parent in _ancestors(path)
                     if str(parent / "package.json") in files), None)
    if manifest is None:
        raise ValueError("no owning package.json")
    metadata = load(manifest) if load is not None else _json(read(manifest))
    specs = [metadata.get(section, {}).get(package) for section in ("dependencies", "devDependencies")
             if isinstance(metadata.get(section, {}), dict) and package in metadata.get(section, {})]
    if not specs or len(set(specs)) != 1 or not isinstance(specs[0], str):
        raise ValueError("dependency must have one unambiguous direct declaration")
    declaration = specs[0]
    for parent in _ancestors(manifest):
        lock_path = str(parent / "package-lock.json")
        if lock_path in files:
            lock = load(lock_path) if load is not None else _json(read(lock_path))
            if lock.get("lockfileVersion") not in (2, 3) or not isinstance(lock.get("packages"), dict):
                raise ValueError("only npm package-lock v2/v3 packages are supported")
            packages = lock["packages"]
            owner = str(PurePosixPath(manifest).parent.relative_to(parent))
            importer = packages.get("" if owner == "." else owner)
            if not isinstance(importer, dict) or not any(
                isinstance(importer.get(section), dict) and importer[section].get(package) == declaration
                for section in ("dependencies", "devDependencies")
            ):
                raise ValueError("package-lock importer does not match package.json")
            for directory in _ancestors(path):
                if not directory.is_relative_to(parent):
                    break
                key = str(directory.relative_to(parent) / "node_modules" / package)
                if key not in packages:
                    continue
                installed = packages[key]
                if not isinstance(installed, dict) or installed.get("link") or installed.get("name", package) != package:
                    raise ValueError("linked or aliased dependencies are not supported")
                version = installed.get("version")
                if not isinstance(version, str) or not EXACT_VERSION.fullmatch(version):
                    raise ValueError("lockfile does not resolve an exact npm version")
                if not _matches_declaration(version, declaration):
                    raise ValueError("package-lock version does not satisfy the dependency declaration")
                return version, lock_path, _line(read(lock_path), key)
            raise ValueError("dependency installation is absent from package-lock")
        yarn_path = str(parent / "yarn.lock")
        if yarn_path in files:
            workspace = metadata.get("name")
            if not isinstance(workspace, str) or not workspace:
                raise ValueError("Yarn workspace package.json must declare a name")
            owner = PurePosixPath(manifest).parent.relative_to(parent).as_posix()
            version, line = yarn_registry_pin(
                read(yarn_path), workspace=workspace, owner=owner, package=package, declaration=declaration,
            )
            if not _matches_declaration(version, declaration.removeprefix("npm:")):
                raise ValueError("Yarn lock version does not satisfy the dependency declaration")
            return version, yarn_path, line
        if any(str(parent / name) in files for name in ("npm-shrinkwrap.json", "pnpm-lock.yaml", "bun.lock", "bun.lockb")):
            raise ValueError("this dependency lockfile format is not supported")
    if not EXACT_VERSION.fullmatch(declaration):
        raise ValueError("an exact dependency version or supported npm lockfile is required")
    return declaration, manifest, _line(read(manifest), package)


def _entry(metadata, package, module):
    subpath = "." if module == package else "./" + module[len(package) + 1:]
    if "exports" in metadata:
        exports = metadata["exports"]
        if isinstance(exports, dict) and any(key.startswith(".") for key in exports):
            if subpath not in exports:
                raise ValueError("subpath is unavailable or requires unsupported export patterns")
            target = exports[subpath]
        elif subpath == ".":
            target = exports
        else:
            raise ValueError("package does not declare this subpath")
        if isinstance(target, dict):
            if set(target) - {"types", "import", "require", "default"}:
                raise ValueError("runtime-specific export conditions need an explicit environment")
            target = next((value for key, value in target.items() if key in {"import", "default"}), None)
        if not isinstance(target, str) or not target.startswith("./"):
            raise ValueError("conditional, blocked or nonliteral package exports are not supported")
    elif subpath == ".":
        target = metadata.get("main", "./index.js")
    else:
        target = subpath
    if not isinstance(target, str):
        raise ValueError("package entry must be a literal path")
    path = PurePosixPath(target)
    if path.is_absolute() or ".." in path.parts or "node_modules" in path.parts or "\\" in target:
        raise ValueError("package entry is outside the supported source root")
    if not str(path).endswith((".js", ".mjs")) or (str(path).endswith(".js") and metadata.get("type") != "module"):
        raise ValueError("only explicit JavaScript ESM runtime entries are supported")
    return path.as_posix()


def _exports(path, code, resolve_export=None):
    exports = {}
    stars = {}
    for node in _tree(path, code).named_children:
        if node.type != "export_statement":
            continue
        if _type_only(node):
            continue
        if (source := node.child_by_field_name("source")) is not None:
            if resolve_export is None:
                raise ValueError("re-exported dependency entry needs transitive export resolution")
            target = resolve_export(_literal(source))
            clause = next((child for child in node.named_children if child.type == "export_clause"), None)
            namespace = next((child for child in node.named_children if child.type == "namespace_export"), None)
            if clause is not None:
                for specifier in clause.named_children:
                    if specifier.type != "export_specifier" or _type_only(specifier):
                        continue
                    name = _text(specifier.child_by_field_name("name"))
                    alias = _text(specifier.child_by_field_name("alias")) or name
                    if name not in target:
                        raise ValueError("re-export does not resolve to a known runtime binding")
                    exports[alias] = node.start_point.row + 1
            elif namespace is not None:
                exports[_text(namespace.named_children[0])] = node.start_point.row + 1
            else:
                for name in target.keys() - {"default"}:
                    if name in stars:
                        raise ValueError("overlapping star exports need binding-identity resolution")
                    stars[name] = node.start_point.row + 1
            continue
        if any(child.type == "default" for child in node.children):
            exports["default"] = node.start_point.row + 1
            continue
        declaration = node.child_by_field_name("declaration")
        if declaration is not None:
            if declaration.type in {"function_declaration", "generator_function_declaration", "class_declaration"}:
                exports[_text(declaration.child_by_field_name("name"))] = node.start_point.row + 1
            elif declaration.type in {"lexical_declaration", "variable_declaration"}:
                for variable in declaration.named_children:
                    if variable.type != "variable_declarator":
                        continue
                    name = variable.child_by_field_name("name")
                    if name is None or name.type != "identifier":
                        raise ValueError("destructured dependency exports are not supported")
                    exports[_text(name)] = node.start_point.row + 1
            else:
                raise ValueError("unsupported runtime export declaration")
        else:
            clause = next((child for child in node.named_children if child.type == "export_clause"), None)
            if clause is None:
                raise ValueError("unsupported export statement")
            for specifier in clause.named_children:
                if specifier.type == "export_specifier" and not _type_only(specifier):
                    name = specifier.child_by_field_name("alias") or specifier.child_by_field_name("name")
                    exports[_text(name)] = specifier.start_point.row + 1
    return {**stars, **exports}


def discover_js_dependency_imports(checkout, sources, patch, base, head, *, resolve, tags):
    from marshal_core.review_patch_locations import patch_locations

    locations = patch_locations(patch)
    checkouts = {"local": checkout, **sources}

    @lru_cache
    def files(repo, commit):
        return set(_git(checkouts[repo], "ls-tree", "-r", "--name-only", "-z", commit).split("\0"))

    @lru_cache
    def read(repo, commit, path):
        limit = {"package-lock.json": 8_000_000, "yarn.lock": YARN_LOCK_MAX_BYTES}.get(PurePosixPath(path).name, 256_000)
        if int(_git(checkouts[repo], "cat-file", "-s", f"{commit}:{path}")) > limit:
            raise ValueError(f"dependency source exceeds size limit: {path}")
        return _git(checkouts[repo], "show", f"{commit}:{path}")

    @lru_cache
    def metadata_at(repo, commit, path):
        return _json(read(repo, commit, path))

    @lru_cache
    def surface(package, commit, module):
        metadata = metadata_at(package, commit, "package.json")
        if metadata.get("name") != package:
            raise ValueError("dependency checkout package name does not match its configured alias")
        entry = _entry(metadata, package, module)
        graph = {}
        active = set()

        def visit(path):
            if path in active or len(graph) >= 12 or len(active) >= 8:
                raise ValueError("cyclic or oversized re-export graph is outside the scan limit")
            code = read(package, commit, path)
            if len(code) > 12000:
                raise ValueError("dependency export source exceeds the evidence limit")
            graph[path] = code
            active.add(path)

            def resolve_export(specifier):
                if not specifier.startswith(".") or any(c in specifier for c in ("?", "#", "\\")):
                    raise ValueError("only relative ESM re-exports within one dependency are supported")
                target = posixpath.normpath(str(PurePosixPath(path).parent / specifier))
                if target.startswith("../") or not target.endswith((".js", ".mjs")):
                    raise ValueError("re-export escapes the package or requires unsupported resolution")
                if target.endswith(".js") and metadata.get("type") != "module":
                    raise ValueError("re-export module format is ambiguous")
                if any(str(parent / "package.json") in files(package, commit)
                       for parent in _ancestors(target) if str(parent) != "."):
                    raise ValueError("nested package module scope is outside the scan limit")
                return visit(target)

            try:
                return _exports(path, code, resolve_export)
            finally:
                active.remove(path)

        exported = visit(entry)
        return entry, graph[entry], exported, metadata, graph

    candidates, snippets, coverage = [], {}, []

    def excerpt(repo, revision, role, path, line, anchor, *, full=False):
        code = read(repo, revision, path)
        start = 1 if full else max(1, line - 3)
        text = code if full else "".join(code.splitlines(keepends=True)[start - 1:line + 6])
        item = ReviewSourceExcerpt(repository=repo, revision=revision, role=role, path=path,
                                   start_line=start, text=text, sha256=sha256(text.encode()).hexdigest(), paths=[anchor])
        snippets[item.model_dump_json()] = item

    head_files, base_files = files("local", head), files("local", base)
    config_directories = {
        PurePosixPath(path).parent for path in locations
        if PurePosixPath(path).name in {"package.json", "package-lock.json", "yarn.lock"}
    }
    paths = {
        path for path in head_files if path.endswith(JS_SUFFIXES)
        and (path in locations or config_directories.intersection(PurePosixPath(path).parents))
    }
    for package, source in sorted(sources.items()):
        try:
            selected_paths = _consumer_paths(checkout, head, paths, locations, package)
        except (UnicodeDecodeError, ValueError) as error:
            coverage.append({"dependency": package, "status": "unavailable", "reason": str(error)})
            selected_paths = sorted(paths & locations.keys())
        if len(selected_paths) > MAX_CONSUMER_FILES:
            coverage.append({"dependency": package, "status": "unavailable",
                             "reason": f"consumer scan capped at {MAX_CONSUMER_FILES} files"})
        for path in selected_paths[:MAX_CONSUMER_FILES]:
            row = {"dependency": package, "consumer_path": path, "mechanism": "javascript_esm_imports",
                   "environment": "node_esm"}
            try:
                code = read("local", head, path)
                required = _imports(path, code, package)
                if not required:
                    continue
                previous = _imports(path, read("local", base, path), package) if path in base_files else []
                version, config, config_line = _pin(
                    path, package, head_files, lambda p: read("local", head, p),
                    load=lambda p: metadata_at("local", head, p),
                )
                commit = resolve(source, version)
                if commit is None:
                    raise ValueError(f"pinned dependency release is not available locally: {version}")
                row.update(version=version, revision=commit, config_path=config)
                old_pin = None
                if previous:
                    try:
                        old_pin = _pin(path, package, base_files, lambda p: read("local", base, p),
                                       load=lambda p: metadata_at("local", base, p))[0]
                    except ValueError:
                        pass
                old_imports = {(module, member) for module, member, _ in previous}
                checked = 0
                for module, member, line in required:
                    if (module, member) in old_imports and version == old_pin:
                        continue
                    anchor = path
                    if locations.get(path, {}).get(line) != "changed_line":
                        import_anchor = _import_anchor(path, code, line, locations.get(path, {}))
                        if import_anchor is not None:
                            line = import_anchor
                        else:
                            if config not in locations:
                                continue
                            anchor = config
                            line = next((number for number, state in locations[config].items() if state == "changed_line"), 0)
                            if not line:
                                continue
                    entry, _, exports, metadata, graph = surface(package, commit, module)
                    if metadata.get("version") != version:
                        raise ValueError("dependency package version differs from the selected release")
                    checked += 1
                    if member in exports:
                        continue
                    if (module, member) in old_imports:
                        old_commit = resolve(source, old_pin) if old_pin else None
                        if old_commit is None:
                            raise ValueError("prior dependency version is unresolved; cannot attribute this failure to the PR")
                        _, _, old_exports, old_metadata, _ = surface(package, old_commit, module)
                        if old_metadata.get("version") != old_pin:
                            raise ValueError("prior dependency package version differs from its selected release")
                        if member not in old_exports:
                            # A persistent missing import is not introduced by a pin change.
                            continue
                    compatible = None
                    for reference in dict.fromkeys([*([old_pin] if old_pin else []), *tags(source)]):
                        other = resolve(source, reference)
                        if other is None or other == commit:
                            continue
                        try:
                            other_entry, _, other_exports, other_metadata, other_graph = surface(package, other, module)
                        except ValueError:
                            continue
                        if other_metadata.get("version") != reference.removeprefix("v"):
                            continue
                        if member in other_exports:
                            compatible = (other_metadata.get("version"), other, other_entry, other_exports[member], other_graph)
                            break
                    if compatible is None or not isinstance(compatible[0], str):
                        raise ValueError(f"missing export {member} has no locally verified compatible release")
                    candidate = VersionedImportCandidate(
                        profile="npm-node-esm", dependency_repository=package, dependency_revision=commit,
                        version=version, compatible_version=compatible[0], module=module, member=member,
                        config_path=config, config_line=config_line, anchor_path=anchor, line=line,
                        consumer=PinnedImportSite(repository="local", revision=head, path=path,
                                                  line=next(n for mod, name, n in required if (mod, name) == (module, member))),
                        present_members=sorted({name for mod, name, _ in required if mod == module and name in exports}),
                    )
                    excerpt("local", head, "head", path, required[0][2], anchor)
                    excerpt("local", head, "head", config, config_line, anchor)
                    excerpt(package, commit, "dependency", "package.json", 1, anchor, full=True)
                    for source_path in graph:
                        excerpt(package, commit, "dependency", source_path, 1, anchor, full=True)
                    excerpt(package, compatible[1], "dependency", "package.json", 1, anchor, full=True)
                    for source_path in compatible[4]:
                        excerpt(package, compatible[1], "dependency", source_path, 1, anchor, full=True)
                    candidates.append(candidate)
                    if len(candidates) >= 20:
                        coverage.append({**row, "status": "unavailable", "reason": "candidate scan capped at 20"})
                        return candidates, list(snippets.values()), coverage
                coverage.append({**row, "status": "checked" if checked else "unchanged", "imports_checked": checked})
            except (ValueError, RecursionError, TypeError, KeyError) as error:
                coverage.append({**row, "status": "unavailable", "reason": str(error)})
    return candidates, list(snippets.values()), coverage
