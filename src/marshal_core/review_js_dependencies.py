"""Conservative ESM import checks against exact, locally available npm releases.

Only static source is parsed. Package installation, build scripts and application
modules are never executed. Unknown resolution or export surfaces are coverage gaps.
"""

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import PurePosixPath
import posixpath
import re

from marshal_core.review_api import (
    AmbiguousExport, BlockedPackageExport, ExportBindingFailure, ImportBindingFailure, ModulePathFailure, PinnedImportSite,
    ReviewSourceExcerpt, VersionedImportCandidate,
)
from marshal_core.review_evidence import _git
from marshal_core.review_js_export_bindings import _identifier, module_bindings
from marshal_core.review_yarn_lock import YARN_LOCK_MAX_BYTES, yarn_classic_registry_pin, yarn_registry_pin


JS_SUFFIXES = (".js", ".mjs", ".jsx", ".ts", ".mts", ".tsx")
EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z")
# Plain stable versions within npm's safe integer range.
_STABLE_VERSION = r"(?:0|[1-9][0-9]{0,14})(?:\.(?:0|[1-9][0-9]{0,14})){2}"
_STABLE_NPM_RANGE = re.compile(rf"(?:\*|[~^]?{_STABLE_VERSION})\Z")
MAX_CONSUMER_FILES = 200
MAX_JS_SOURCE_BYTES = 256_000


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


def _export_name(node):
    if node.type == "string":
        name = _text(node)[1:-1]
        if "\\" in name:
            raise ValueError("escaped export names are outside the static export check")
        return name
    return _identifier(node)


def _import_bindings(node):
    clause = next((child for child in node.named_children if child.type == "import_clause"), None)
    if clause is None:
        return
    for child in clause.named_children:
        if child.type == "identifier":
            yield "default", _text(child), node.start_point.row + 1
        elif child.type == "named_imports":
            for specifier in child.named_children:
                if specifier.type == "import_specifier" and not _type_only(specifier):
                    name = _export_name(specifier.child_by_field_name("name"))
                    yield name, _text(specifier.child_by_field_name("alias")) or name, specifier.start_point.row + 1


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
        rows.extend((module, name, line) for name, _, line in _import_bindings(node))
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


def _json_properties(node):
    if node is None or node.type != "object":
        return {}
    return {
        json.loads(_text(pair.child_by_field_name("key"))): pair.child_by_field_name("value")
        for pair in node.named_children if pair.type == "pair"
    }


def _json_object_tree(code):
    # The parentheses preserve line numbers and make the JSON object an expression.
    tree = _tree("package-metadata.js", f"({code})")
    return tree.named_children[0].named_children[0].named_children[0]


@lru_cache(maxsize=2)
def _json_pin_lines(code, *, lockfile):
    root = _json_properties(_json_object_tree(code))
    if lockfile:
        return {
            package: version.start_point.row + 1
            for package, entry in _json_properties(root.get("packages")).items()
            if (version := _json_properties(entry).get("version")) is not None
        }
    return {
        package: value.start_point.row + 1
        for section in ("devDependencies", "dependencies")
        for package, value in _json_properties(root.get(section)).items()
    }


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


@dataclass(frozen=True)
class _NpmLockConstraint:
    manifest_path: str
    declaration: str
    installed_key: str
    satisfies: bool
    stale_declaration: str | None = None


@dataclass(frozen=True)
class _DependencyPin:
    version: str
    path: str
    line: int
    integrity: str | None = None
    constraint: _NpmLockConstraint | None = None


class _NpmPinError(ValueError):
    def __init__(self, pin, reason):
        self.pin = pin
        super().__init__(reason)


def _pin(path, package, files, read, *, load=None, allow_pnpm=False):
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
            if not isinstance(importer, dict):
                raise ValueError("package-lock importer does not match package.json")
            importer_specs = [
                importer[section][package]
                for section in ("dependencies", "devDependencies")
                if isinstance(importer.get(section), dict) and package in importer[section]
            ]
            stale = None
            if declaration not in importer_specs:
                if (not importer_specs or any(not isinstance(spec, str) or spec != importer_specs[0]
                                              for spec in importer_specs)
                        or not _STABLE_NPM_RANGE.fullmatch(importer_specs[0])
                        or not _STABLE_NPM_RANGE.fullmatch(declaration)):
                    raise ValueError("package-lock importer does not match package.json")
                stale = importer_specs[0]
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
                compatible = _matches_declaration(version, declaration)
                integrity = installed.get("integrity")
                if "integrity" in installed and not isinstance(integrity, str):
                    raise ValueError("package-lock integrity must be a string")
                constraint = None
                if _STABLE_NPM_RANGE.fullmatch(declaration) and re.fullmatch(_STABLE_VERSION, version):
                    constraint = _NpmLockConstraint(manifest, declaration, key, compatible, stale)
                elif stale is not None:
                    raise ValueError("package-lock importer does not match package.json")
                pin = _DependencyPin(
                    version, lock_path, _json_pin_lines(read(lock_path), lockfile=True)[key], integrity, constraint,
                )
                if not compatible:
                    raise _NpmPinError(pin, "package-lock version does not satisfy the dependency declaration")
                if stale is not None and not _matches_declaration(version, stale):
                    raise _NpmPinError(pin, "package-lock version does not satisfy the recorded importer declaration")
                return pin
            raise ValueError("dependency installation is absent from package-lock")
        yarn_path = str(parent / "yarn.lock")
        if yarn_path in files:
            text = read(yarn_path)
            if "# yarn lockfile v1" in text.splitlines()[:5]:
                version, line, integrity = yarn_classic_registry_pin(text, package=package, declaration=declaration)
                if not _matches_declaration(version, declaration):
                    raise ValueError("Yarn lock version does not satisfy the dependency declaration")
                return _DependencyPin(version, yarn_path, line, integrity)
            workspace = metadata.get("name")
            if not isinstance(workspace, str) or not workspace:
                raise ValueError("Yarn workspace package.json must declare a name")
            owner = PurePosixPath(manifest).parent.relative_to(parent).as_posix()
            version, line = yarn_registry_pin(
                text, workspace=workspace, owner=owner, package=package, declaration=declaration,
            )
            if not _matches_declaration(version, declaration.removeprefix("npm:")):
                raise ValueError("Yarn lock version does not satisfy the dependency declaration")
            return _DependencyPin(version, yarn_path, line)
        pnpm_path = str(parent / "pnpm-lock.yaml")
        if allow_pnpm and pnpm_path in files:
            from marshal_core.review_pnpm_lock import pnpm_registry_pin

            sections = [section for section in ("dependencies", "devDependencies")
                        if isinstance(metadata.get(section), dict) and package in metadata[section]]
            version, line, integrity, resolved_declaration = pnpm_registry_pin(
                read(pnpm_path), owner=PurePosixPath(manifest).parent.relative_to(parent).as_posix(),
                package=package, declaration=declaration, sections=sections,
            )
            if not EXACT_VERSION.fullmatch(version) or not _matches_declaration(version, resolved_declaration):
                raise ValueError("pnpm lock version does not satisfy the dependency declaration")
            return _DependencyPin(version, pnpm_path, line, integrity)
        if any(str(parent / name) in files for name in ("npm-shrinkwrap.json", "pnpm-lock.yaml", "bun.lock", "bun.lockb")):
            raise ValueError("this dependency lockfile format is not supported")
    if not EXACT_VERSION.fullmatch(declaration):
        raise ValueError("an exact dependency version or supported npm lockfile is required")
    return _DependencyPin(declaration, manifest, _json_pin_lines(read(manifest), lockfile=False)[package])


_NO_EXPORT_CONDITION = object()
_EMPTY_EXPORT_ARRAY = object()


class _InvalidPackageTarget(ValueError):
    """A target Node can skip while evaluating an exports array."""


class _BlockedExport(ValueError):
    def __init__(self, subpath, keys, conditions=(), *, reason="null_target", pattern=None):
        super().__init__(f"package export {subpath} cannot be imported ({reason})")
        self.subpath = subpath
        self.keys = keys
        self.conditions = conditions
        self.reason = reason
        self.pattern = pattern


def _node_esm_export_target(target, *, excluded="require"):
    """Resolve supported conditions in order, preserving a blocked target."""
    if isinstance(target, list):
        if not target:
            return _EMPTY_EXPORT_ARRAY, ()
        last = _NO_EXPORT_CONDITION, ()
        failure = None
        for index, branch in enumerate(target):
            try:
                selected, nested = _node_esm_export_target(branch, excluded=excluded)
            except _InvalidPackageTarget as error:
                failure = error
                continue
            if selected is _NO_EXPORT_CONDITION:
                continue
            choice = selected, (index, *nested)
            if selected is None or selected is _EMPTY_EXPORT_ARRAY:
                last = choice
                failure = None
                continue
            return choice
        if failure is not None:
            raise failure
        return last
    if target is None:
        return None, ()
    if isinstance(target, str):
        if not target.startswith("./"):
            raise _InvalidPackageTarget("package export target must stay inside the package root")
        if not any(char in target for char in ("\\", "?", "#", "%")) and any(
            part.lower() in {".", "..", "node_modules"} for part in target[2:].split("/")
        ):
            raise _InvalidPackageTarget("package export target contains an invalid path segment")
        return target, ()
    if not isinstance(target, dict):
        raise _InvalidPackageTarget("package export target is not a path, condition, array or null")
    if any(re.fullmatch(r"0|[1-9][0-9]{0,9}", key) and int(key) < 4294967295 for key in target):
        raise ValueError("numeric package export condition keys are invalid")
    for condition, branch in target.items():
        if condition in {"types", excluded}:
            continue
        if condition not in {"node", "import", "require", "default"}:
            raise ValueError("runtime-specific export conditions need an explicit environment")
        selected, nested = _node_esm_export_target(branch, excluded=excluded)
        if selected is not _NO_EXPORT_CONDITION:
            return selected, (condition, *nested)
    return _NO_EXPORT_CONDITION, ()


def _subpath_export_pattern(exports, subpath):
    matches = []
    for key in exports:
        if key.count("*") != 1:
            continue
        prefix, suffix = key.split("*")
        if len(subpath) >= len(key) and subpath.startswith(prefix) and subpath.endswith(suffix):
            matches.append((key, subpath[len(prefix):len(subpath) - len(suffix)]))
    return max(matches, key=lambda match: (match[0].index("*"), len(match[0])), default=None)


def _entry(metadata, package, module, *, require=False):
    subpath = "." if module == package else "./" + module[len(package) + 1:]
    exports = metadata.get("exports")
    if exports is not None:
        if not isinstance(exports, (str, list, dict)):
            raise ValueError("package exports use an unsupported value")
        if subpath != "." and (
            any(char in subpath for char in ("*", "\\", "?", "#", "%"))
            or any(part.lower() in {"", ".", "..", "node_modules"} for part in subpath[2:].split("/"))
        ):
            raise ValueError("package export subpath requires unsupported resolution")
        keys = ("exports",)
        pattern = None
        if isinstance(exports, dict) and any(key.startswith(".") for key in exports):
            if not all(key.startswith(".") for key in exports):
                raise ValueError("mixed subpath and condition export keys are invalid")
            chosen = subpath
            if chosen not in exports:
                match = _subpath_export_pattern(exports, subpath)
                if match is None:
                    raise _BlockedExport(subpath, keys, reason="unexported_subpath")
                chosen, captured = match
                pattern = chosen
            target = exports[chosen]
            keys += (chosen,)
        elif subpath == ".":
            target = exports
        else:
            raise _BlockedExport(subpath, keys, reason="unexported_subpath")
        target, selected_keys = _node_esm_export_target(target, excluded="import" if require else "require")
        conditions = tuple(key for key in selected_keys if isinstance(key, str))
        if target is None or target is _EMPTY_EXPORT_ARRAY:
            reason = "empty_target_array" if target is _EMPTY_EXPORT_ARRAY else "null_target"
            raise _BlockedExport(subpath, (*keys, *selected_keys), conditions, reason=reason, pattern=pattern)
        if target is _NO_EXPORT_CONDITION:
            raise _BlockedExport(subpath, keys, reason="unmatched_conditions", pattern=pattern)
        if not isinstance(target, str) or not target.startswith("./"):
            raise ValueError("conditional, blocked or nonliteral package exports are not supported")
        if pattern is not None:
            target = target.replace("*", captured)
    elif subpath == ".":
        target = metadata.get("main", "./index.js")
    else:
        target = subpath
    if not isinstance(target, str):
        raise ValueError("package entry must be a literal path")
    path = PurePosixPath(target)
    if (path.is_absolute() or ".." in path.parts or "node_modules" in path.parts or target.endswith("/")
            or any(char in target for char in ("\\", "?", "#", "%"))):
        raise ValueError("package entry is outside the supported source root")
    if not str(path).endswith((".js", ".mjs")) or (str(path).endswith(".js") and metadata.get("type") != "module"):
        raise ValueError("only explicit JavaScript ESM runtime entries are supported")
    return path.as_posix()


class _InvalidExportBinding(ValueError):
    def __init__(self, path, line, binding, exported_name, *, target_path=None):
        location = f"in {target_path} (re-exported at {path}:{line})" if target_path else f"at {path}:{line}"
        super().__init__(f"export binding {binding} is missing {location}")
        self.failure = ExportBindingFailure(
            path=path, line=line, binding=binding, exported_name=exported_name, target_path=target_path,
        )


class _AbsentModulePath(ValueError):
    def __init__(self, path, line, target_path, *, reference):
        super().__init__(f"{reference} target {target_path} is absent in the pinned tree at {path}:{line}")
        self.failure = ModulePathFailure(path=path, line=line, target_path=target_path, reference=reference)


class _MissingEntrySource(ValueError):
    def __init__(self, path):
        super().__init__(f"selected entry is absent from the pinned Git tree: {path}")
        self.path = path


class _MissingImportBinding(ValueError):
    def __init__(self, path, line, target_path, binding, local_name):
        super().__init__(f"import binding {binding} is missing in {target_path} at {path}:{line}")
        self.failure = ImportBindingFailure(
            path=path, line=line, target_path=target_path, binding=binding, local_name=local_name,
        )


class _AmbiguousBinding(ValueError):
    def __init__(self, target, name, bindings, path, line):
        super().__init__(f"ambiguous export {name} in {target} at {path}:{line}")
        self.failure = AmbiguousExport(
            path=target, member=name, bindings=bindings, reference_path=path, reference_line=line,
        )


@dataclass(frozen=True)
class _ExportOrigin:
    path: str
    name: str | None
    kind: str = "local"


@dataclass(frozen=True)
class _ModuleSurface:
    exports: set[str]
    metadata: dict
    graph: dict[str, str]
    failure: ExportBindingFailure | ModulePathFailure | ImportBindingFailure | AmbiguousExport | BlockedPackageExport | None = None
    import_gap: str | None = None
    ambiguous: dict[str, AmbiguousExport] | None = None
    unresolved: set[str] | None = None


def _relative_js_path(specifier):
    return (
        specifier.startswith(("./", "../")) and specifier.endswith((".js", ".mjs"))
        and not any(char in specifier for char in ("?", "#", "%", "\\"))
    )


def _exports(path, code, resolve_relative=None):
    exports = {}
    stars = {}
    tree = _tree(path, code)
    local_bindings = None
    imports = {}
    for node in tree.named_children:
        if node.type != "import_statement" or resolve_relative is None:
            continue
        specifier = _text(node.child_by_field_name("source"))[1:-1]
        bindings = tuple(_import_bindings(node))
        target = None
        if _relative_js_path(specifier):
            target, _ = resolve_relative(specifier, node.start_point.row + 1, reference="import", bindings=bindings)
        for name, local, _ in bindings:
            imports[local] = _ExportOrigin(target, name, "import") if target else _ExportOrigin(path, local, "unknown")

    def add_local(name, binding):
        exports[name] = frozenset({imports.get(binding, _ExportOrigin(path, binding))})

    for node in tree.named_children:
        if node.type != "export_statement":
            continue
        if _type_only(node):
            continue
        if (source := node.child_by_field_name("source")) is not None:
            if resolve_relative is None:
                raise ValueError("re-exported dependency entry needs transitive export resolution")
            clause = next((child for child in node.named_children if child.type == "export_clause"), None)
            namespace = next((child for child in node.named_children if child.type == "namespace_export"), None)
            required = []
            if clause is not None:
                for specifier in clause.named_children:
                    if specifier.type != "export_specifier" or _type_only(specifier):
                        continue
                    name = _export_name(specifier.child_by_field_name("name"))
                    exported = specifier.child_by_field_name("alias")
                    alias = _export_name(exported) if exported is not None else name
                    required.append((name, alias, specifier.start_point.row + 1))
            target_path, target = resolve_relative(_literal(source), node.start_point.row + 1, bindings=required)
            if clause is not None:
                for name, alias, line in required:
                    if name not in target:
                        raise _InvalidExportBinding(path, line, name, alias, target_path=target_path)
                    exports[alias] = target[name]
            elif namespace is not None:
                name = next(child for child in namespace.named_children if child.type != "comment")
                exports[_export_name(name)] = frozenset({_ExportOrigin(target_path, None)})
            else:
                for name, origins in target.items():
                    if name != "default":
                        stars[name] = stars.get(name, frozenset()) | origins
            continue
        declaration = node.child_by_field_name("declaration")
        if any(child.type == "default" for child in node.children):
            binding = _text(declaration.child_by_field_name("name")) if declaration is not None else ""
            add_local("default", binding or "*default*")
            continue
        if declaration is not None:
            if declaration.type in {"function_declaration", "generator_function_declaration", "class_declaration"}:
                name = _identifier(declaration.child_by_field_name("name"))
                add_local(name, name)
            elif declaration.type in {"lexical_declaration", "variable_declaration"}:
                for variable in declaration.named_children:
                    if variable.type != "variable_declarator":
                        continue
                    name = variable.child_by_field_name("name")
                    if name is None or name.type != "identifier":
                        raise ValueError("destructured dependency exports are not supported")
                    name = _identifier(name)
                    add_local(name, name)
            else:
                raise ValueError("unsupported runtime export declaration")
        else:
            clause = next((child for child in node.named_children if child.type == "export_clause"), None)
            if clause is None:
                raise ValueError("unsupported export statement")
            if local_bindings is None:
                local_bindings = module_bindings(tree)
            for specifier in clause.named_children:
                if specifier.type == "export_specifier" and not _type_only(specifier):
                    name = specifier.child_by_field_name("name")
                    binding = _identifier(name)
                    alias = _export_name(specifier.child_by_field_name("alias") or name)
                    line = specifier.start_point.row + 1
                    if binding not in local_bindings:
                        raise _InvalidExportBinding(path, line, binding, alias)
                    add_local(alias, binding)
    return {**stars, **exports}


def esm_export_surface(entry, metadata, tree, read):
    """Analyze the selected ESM entry using a bounded, static package file reader."""
    graph = {}
    exported_by_path = {}
    active = set()
    pending_imports = []

    def visit(path):
        if tree.get(path) not in {"100644", "100755"}:
            raise ValueError(f"provider source is unavailable or is not a regular file: {path}")
        if path in exported_by_path:
            return exported_by_path[path]
        if path in active or len(graph) >= 12 or len(active) >= 8:
            raise ValueError("cyclic re-export or oversized module graph is outside the scan limit")
        code = read(path)
        graph[path] = code
        active.add(path)

        def resolve_relative(specifier, line, *, reference="reexport", bindings=()):
            if not _relative_js_path(specifier):
                raise ValueError("only relative ESM re-exports within one dependency are supported")
            target = posixpath.normpath(str(PurePosixPath(path).parent / specifier))
            if target.startswith("../") or not target.endswith((".js", ".mjs")):
                raise ValueError("re-export escapes the package or requires unsupported resolution")
            if reference == "reexport" and target.endswith(".js") and metadata.get("type") != "module":
                raise ValueError("re-export module format is ambiguous")
            if any(tree.get(str(parent)) not in {None, "040000"} for parent in _ancestors(target)):
                raise ValueError("re-export path through a non-directory entry is outside the scan limit")
            if any(str(parent / "package.json") in tree
                   for parent in _ancestors(target) if str(parent) != "."):
                raise ValueError("nested package module scope is outside the scan limit")
            if target not in tree:
                raise _AbsentModulePath(path, line, target, reference=reference)
            if reference == "import":
                if tree[target] not in {"100644", "100755"}:
                    raise ValueError("relative import target is not a regular file")
                if target.endswith(".mjs") or metadata.get("type") == "module":
                    if required := tuple(bindings):
                        pending_imports.append((path, target, required))
                    return target, {}
                return None, {}
            available = visit(target)
            if bindings:
                pending_imports.append((path, target, bindings))
            return target, available

        try:
            exported_by_path[path] = _exports(path, code, resolve_relative)
            return exported_by_path[path]
        finally:
            active.remove(path)

    def resolve_origins(origins, seen=frozenset()):
        resolved = set()
        for origin in origins:
            if origin.kind != "import":
                resolved.add(origin)
                continue
            target = exported_by_path.get(origin.path, {}).get(origin.name)
            if target is None or origin in seen:
                resolved.add(_ExportOrigin(origin.path, origin.name, "unknown"))
            else:
                resolved.update(resolve_origins(target, seen | {origin}))
        return resolved

    def classify(origins):
        resolved = resolve_origins(origins)
        confirmed = [(origin.path, origin.name) for origin in resolved if origin.kind == "local"]
        if len(confirmed) > 1:
            return sorted(confirmed, key=lambda item: (item[0], item[1] is not None, item[1] or "")), False
        return [], len(resolved) > 1

    exported = None
    import_gap = None
    try:
        exported = visit(entry)
        # Resolve imports after calculating exports so ordinary import cycles can
        # reuse an already computed export surface.
        for path, target, required in pending_imports:
            available = visit(target)
            for binding, local_name, line in required:
                if binding not in available:
                    raise _MissingImportBinding(path, line, target, binding, local_name)
        for path, target, required in pending_imports:
            for binding, _, line in required:
                bindings, unresolved = classify(exported_by_path[target][binding])
                if bindings:
                    raise _AmbiguousBinding(target, binding, bindings, path, line)
                if unresolved:
                    import_gap = f"cannot establish distinct export bindings for {target}:{binding}"
    except (_InvalidExportBinding, _AbsentModulePath, _MissingImportBinding, _AmbiguousBinding) as error:
        return _ModuleSurface(set(), metadata, graph, failure=error.failure)
    except (ValueError, RecursionError, TypeError, KeyError) as error:
        if exported is None:
            raise
        import_gap = str(error)
    ambiguous = {}
    unresolved_members = set()
    for name, origins in exported.items():
        bindings, unresolved = classify(origins)
        if bindings:
            ambiguous[name] = AmbiguousExport(path=entry, member=name, bindings=bindings)
        elif unresolved:
            unresolved_members.add(name)
    return _ModuleSurface(
        set(exported) - ambiguous.keys() - unresolved_members, metadata, graph,
        import_gap=import_gap, ambiguous=ambiguous, unresolved=unresolved_members,
    )


def discover_js_dependency_imports(checkout, sources, patch, base, head, *, resolve, tags):
    from marshal_core.review_patch_locations import patch_locations

    locations = patch_locations(patch)
    checkouts = {"local": checkout, **sources}

    @lru_cache
    def entries(repo, commit):
        listing = _git(checkouts[repo], "ls-tree", "-rt", "-z", "--full-tree", commit)
        result = {}
        for record in listing.split("\0"):
            if record:
                header, path = record.split("\t", 1)
                result[path] = header.split(" ", 1)[0]
        return result

    @lru_cache
    def files(repo, commit):
        return {path for path, mode in entries(repo, commit).items() if mode != "040000"}

    @lru_cache
    def read(repo, commit, path):
        limit = {"package-lock.json": 8_000_000, "yarn.lock": YARN_LOCK_MAX_BYTES}.get(
            PurePosixPath(path).name, MAX_JS_SOURCE_BYTES,
        )
        if int(_git(checkouts[repo], "cat-file", "-s", f"{commit}:{path}")) > limit:
            raise ValueError(f"dependency source exceeds size limit: {path}")
        return _git(checkouts[repo], "show", f"{commit}:{path}")

    @lru_cache
    def manifest_lines(path):
        return _json_pin_lines(read("local", head, path), lockfile=False)

    def record_lock_constraint(row, pin):
        constraint = pin.constraint
        if constraint is None:
            return
        manifest_path = constraint.manifest_path
        lock_changed = locations.get(pin.path, {}).get(pin.line) == "changed_line"
        if not lock_changed and manifest_path not in locations:
            return
        line = manifest_lines(manifest_path).get(row["dependency"])
        if line is None or (not lock_changed and locations[manifest_path].get(line) != "changed_line"):
            return
        row["npm_lock_constraint"] = {
            "manifest_path": manifest_path, "manifest_line": line,
            "declaration": constraint.declaration, "installed_key": constraint.installed_key,
            "satisfies": constraint.satisfies, "version": pin.version, "lockfile": pin.path, "line": pin.line,
        }
        if constraint.stale_declaration is not None:
            row["npm_lock_constraint"]["lock_importer_declaration"] = constraint.stale_declaration
        if not lock_changed:
            row["npm_lock_constraint"].update({
                "anchor_path": manifest_path, "anchor_line": line,
            })

    @lru_cache
    def metadata_at(repo, commit, path):
        return _json(read(repo, commit, path))

    @lru_cache
    def surface(package, commit, module):
        metadata = metadata_at(package, commit, "package.json")
        if metadata.get("name") != package:
            raise ValueError("dependency checkout package name does not match its configured alias")
        try:
            entry = _entry(metadata, package, module)
        except _BlockedExport as blocked:
            target = _json_object_tree(read(package, commit, "package.json"))
            for key in blocked.keys:
                target = target.named_children[key] if isinstance(key, int) else _json_properties(target)[key]
            failure = BlockedPackageExport(
                line=target.start_point.row + 1, subpath=blocked.subpath, conditions=list(blocked.conditions),
                reason=blocked.reason, pattern=blocked.pattern,
                target_indices=[key for key in blocked.keys if isinstance(key, int)],
            )
            return _ModuleSurface(set(), metadata, {}, failure=failure)
        tree = entries(package, commit)
        if entry not in tree and all(tree.get(str(parent)) in {None, "040000"} for parent in _ancestors(entry)):
            raise _MissingEntrySource(entry)
        return esm_export_surface(entry, metadata, tree, lambda path: read(package, commit, path))

    candidates, snippets, coverage = [], {}, []
    reported_link_failures = set()

    def excerpt(repo, revision, role, path, line, anchor, anchor_line, *, full=False):
        code = read(repo, revision, path)
        start = 1 if full else max(1, line - 3)
        text = code if full else "".join(code.splitlines(keepends=True)[start - 1:line + 6])
        item = ReviewSourceExcerpt(repository=repo, revision=revision, role=role, path=path,
                                   start_line=start, text=text, sha256=sha256(text.encode()).hexdigest(),
                                   paths=[anchor], anchor_line=anchor_line)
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
                pin = _pin(
                    path, package, head_files, lambda p: read("local", head, p),
                    load=lambda p: metadata_at("local", head, p),
                )
                record_lock_constraint(row, pin)
                version, config, config_line = pin.version, pin.path, pin.line
                commit = resolve(source, version)
                if commit is None:
                    raise ValueError(f"pinned dependency release is not available locally: {version}")
                row.update(version=version, revision=commit, config_path=config)
                if pin.integrity is not None:
                    row["lock_integrity"] = pin.integrity
                prior_pin = None
                if previous:
                    try:
                        prior_pin = _pin(path, package, base_files, lambda p: read("local", base, p),
                                         load=lambda p: metadata_at("local", base, p))
                    except ValueError:
                        pass
                old_pin = prior_pin.version if prior_pin else None
                unchanged_pin = prior_pin is not None and (old_pin, prior_pin.integrity) == (version, pin.integrity)
                changed_integrity = pin.integrity is not None and (prior_pin is None or prior_pin.integrity != pin.integrity)
                old_imports = {(module, member) for module, member, _ in previous}
                checked = 0
                import_gaps = set()
                for module, member, line in required:
                    if (module, member) in old_imports and unchanged_pin:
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
                            line = config_line
                    if changed_integrity:
                        archive_imports = row.setdefault("archive_imports", {})
                        if module not in archive_imports:
                            archive_imports[module] = list(dict.fromkeys(
                                name for specifier, name, _ in required if specifier == module
                            ))
                    try:
                        selected = surface(package, commit, module)
                    except _MissingEntrySource as error:
                        row["missing_entry"] = {
                            "module": module, "path": error.path,
                            "members": list(dict.fromkeys(name for specifier, name, _ in required if specifier == module)),
                        }
                        raise
                    if selected.metadata.get("version") != version:
                        raise ValueError("dependency package version differs from the selected release")
                    if selected.import_gap is not None:
                        import_gaps.add(selected.import_gap)
                    checked += 1
                    if member in (selected.unresolved or ()):
                        import_gaps.add(f"cannot establish distinct export bindings for {module}:{member}")
                        continue
                    if member in selected.exports:
                        continue
                    link_failure = selected.failure
                    ambiguity = (selected.ambiguous or {}).get(member)
                    failure_key = package, path, module, commit
                    if link_failure is not None and failure_key in reported_link_failures:
                        continue
                    old_members = {name for imported_module, name in old_imports if imported_module == module}
                    if member in old_members or (link_failure is not None and old_members):
                        old_commit = resolve(source, old_pin) if old_pin else None
                        if old_commit is None:
                            raise ValueError("prior dependency version is unresolved; cannot attribute this failure to the PR")
                        prior = surface(package, old_commit, module)
                        if prior.metadata.get("version") != old_pin:
                            raise ValueError("prior dependency package version differs from its selected release")
                        if prior.import_gap is not None:
                            import_gaps.add(prior.import_gap)
                            if link_failure is not None:
                                continue
                        prior_required = old_members if link_failure is not None else {member}
                        if prior.failure is not None or not prior_required <= prior.exports:
                            # This consumer already failed to link the prior module.
                            continue
                    compatible = None
                    for reference in dict.fromkeys([*([old_pin] if old_pin else []), *tags(source)]):
                        other = resolve(source, reference)
                        if other is None or other == commit:
                            continue
                        try:
                            alternative = surface(package, other, module)
                        except ValueError:
                            continue
                        if alternative.metadata.get("version") != reference.removeprefix("v"):
                            continue
                        if member in alternative.exports and (link_failure is None or alternative.import_gap is None):
                            if alternative.import_gap is not None:
                                import_gaps.add(alternative.import_gap)
                            compatible = (alternative.metadata["version"], other, alternative.graph)
                            break
                    if compatible is None or not isinstance(compatible[0], str):
                        raise ValueError(f"missing export {member} has no locally verified compatible release")
                    candidate = VersionedImportCandidate(
                        profile="npm-node-esm", dependency_repository=package, dependency_revision=commit,
                        version=version, compatible_version=compatible[0], module=module, member=member,
                        config_path=config, config_line=config_line, anchor_path=anchor, line=line,
                        consumer=PinnedImportSite(repository="local", revision=head, path=path,
                                                  line=next(n for mod, name, n in required if (mod, name) == (module, member))),
                        present_members=sorted({name for mod, name, _ in required if mod == module
                                                and name in selected.exports}),
                        export_binding_failure=link_failure if isinstance(link_failure, ExportBindingFailure) else None,
                        module_path_failure=link_failure if isinstance(link_failure, ModulePathFailure) else None,
                        import_binding_failure=link_failure if isinstance(link_failure, ImportBindingFailure) else None,
                        ambiguous_export=link_failure if isinstance(link_failure, AmbiguousExport) else ambiguity,
                        blocked_package_export=link_failure if isinstance(link_failure, BlockedPackageExport) else None,
                    )
                    excerpt("local", head, "head", path, required[0][2], anchor, line)
                    excerpt("local", head, "head", config, config_line, anchor, line)
                    excerpt(package, commit, "dependency", "package.json", 1, anchor, line, full=True)
                    for source_path in selected.graph:
                        excerpt(package, commit, "dependency", source_path, 1, anchor, line, full=True)
                    excerpt(package, compatible[1], "dependency", "package.json", 1, anchor, line, full=True)
                    for source_path in compatible[2]:
                        excerpt(package, compatible[1], "dependency", source_path, 1, anchor, line, full=True)
                    candidates.append(candidate)
                    if link_failure is not None:
                        reported_link_failures.add(failure_key)
                    if len(candidates) >= 20:
                        coverage.append({**row, "status": "unavailable", "reason": "candidate scan capped at 20"})
                        return candidates, list(snippets.values()), coverage
                status = "unavailable" if import_gaps else "checked" if checked else "unchanged"
                if import_gaps:
                    row["reason"] = "; ".join(sorted(import_gaps))
                coverage.append({**row, "status": status, "imports_checked": checked})
            except (ValueError, RecursionError, TypeError, KeyError) as error:
                if isinstance(error, _NpmPinError):
                    record_lock_constraint(row, error.pin)
                coverage.append({**row, "status": "unavailable", "reason": str(error)})
    return candidates, list(snippets.values()), coverage
