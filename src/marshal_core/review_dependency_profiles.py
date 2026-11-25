"""Compare required Python imports against dependency pins across build profiles."""

import ast
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
import re

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator
from yaml.nodes import MappingNode, ScalarNode

from marshal_core.review_api import PinnedImportSite, ReviewSourceExcerpt, VersionedImportCandidate, _validate_paths
from marshal_core.review_import_context import _module, _required_imports
from marshal_core.review_import_exports import _export_bindings
from marshal_core.review_patch_locations import patch_locations


class DependencyImportProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version_path: list[str] = Field(min_length=1)
    conditions: dict[str, bool] = Field(default_factory=dict)


class DependencyPins(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    config_path: str
    dependency_repository: str = Field(pattern=r"^\S+$")
    package: str = Field(pattern=r"^[a-zA-Z_]\w*(\.[a-zA-Z_]\w*)*$")
    versions: dict[str, str] = Field(min_length=2)
    max_candidates: int = Field(default=20, ge=1, le=200)

    @field_validator("config_path")
    @classmethod
    def validate_config_path(cls, path):
        _validate_paths([path])
        return path


class DependencyImportSpec(DependencyPins):
    profiles: dict[str, DependencyImportProfile] = Field(min_length=2)


class RequirementImportConsumer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    distribution: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    repository: str = Field(pattern=r"^\S+$")
    revisions: dict[str, str] = Field(min_length=1)
    paths: list[str] = Field(min_length=1, max_length=100)

    @field_validator("paths")
    @classmethod
    def validate_paths(cls, paths):
        return _validate_paths(paths)


class RequirementImportSpec(DependencyPins):
    distribution: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    profile: str = Field(default="requirements", min_length=1)
    consumers: list[RequirementImportConsumer] = Field(min_length=1, max_length=20)


def _pin(node, keys):
    for key in keys:
        if not isinstance(node, MappingNode):
            raise ValueError(f"dependency profile needs a mapping at YAML path: {keys}")
        matches = [value for name, value in node.value if isinstance(name, ScalarNode) and name.value == key]
        if len(matches) != 1:
            raise ValueError(f"dependency profile needs a unique YAML path: {keys}")
        node = matches[0]
    if not isinstance(node, ScalarNode) or node.tag != "tag:yaml.org,2002:str":
        raise ValueError(f"dependency profile pin must be a YAML string: {keys}")
    return node.value, node.start_mark.line + 1


def _parse(text):
    try:
        return ast.parse(text).body
    except SyntaxError:
        return None


def _named_imports(body, conditions, package):
    for node in _required_imports(body, conditions):
        if not isinstance(node, ast.ImportFrom) or node.level or node.module is None:
            continue
        if node.module == package or node.module.startswith(package + "."):
            for alias in node.names:
                if alias.name != "*":
                    yield (node.module, alias.name), alias.lineno, node.lineno


def _binding_reader(dependency, tracked, read):
    @lru_cache
    def paths(revision):
        return tuple(tracked(dependency, revision))

    @lru_cache
    def modules(revision):
        index = defaultdict(list)
        for path in paths(revision):
            if path.endswith(".py") and (owner := _module(dependency, revision, path)) is not None:
                index[owner.name].append(path)
        return index

    @lru_cache
    def source(revision, path):
        code = read(dependency, revision, path)
        return code, _parse(code)

    @lru_cache
    def bindings(revision, module, conditions, possible):
        paths = modules(revision).get(module, [])
        if len(paths) != 1:
            return None
        path, = paths
        code, body = source(revision, path)
        if body is None:
            return None
        names = _export_bindings(body, dict(conditions), possible=possible)
        return (path, code, names) if names is not None else None

    return bindings, modules, paths


def _excerpt(repo, revision, role, path, code, start, end, anchor):
    snippet = "".join(code.splitlines(keepends=True)[start - 1:end])
    return ReviewSourceExcerpt(
        repository=repo, revision=revision, role=role, path=path, start_line=start,
        text=snippet, sha256=sha256(snippet.encode()).hexdigest(), paths=[anchor],
    )


def discover_dependency_imports(patch, repository, base, head, spec, *, tracked, read, resolve):
    dependency = spec.dependency_repository
    if dependency == repository:
        raise ValueError("dependency import profiles require an independent repository")
    config = read(repository, head, spec.config_path)
    try:
        config_tree = yaml.compose(config, Loader=yaml.SafeLoader)
    except yaml.YAMLError as error:
        raise ValueError(f"invalid dependency profile YAML: {spec.config_path}") from error
    profiles = {name: _pin(config_tree, profile.version_path) for name, profile in spec.profiles.items()}
    versions = {version for version, _ in profiles.values()}
    for version in sorted(versions - spec.versions.keys()):
        raise ValueError(f"no dependency revision declared for version {version}")
    revisions = {version: resolve(dependency, spec.versions[version]) for version in sorted(versions)}
    bindings, modules, _ = _binding_reader(dependency, tracked, read)

    def surface(profile, module, possible):
        version, _ = profiles[profile]
        conditions = tuple(sorted(spec.profiles[profile].conditions.items()))
        return bindings(revisions[version], module, conditions, possible)

    candidates, excerpts = [], {}
    reported = set()

    def excerpt(repo, revision, role, path, code, start, end, anchor):
        key = repo, revision, role, path, start, end, anchor
        excerpts[key] = _excerpt(repo, revision, role, path, code, start, end, anchor)

    base_paths, head_paths = set(tracked(repository, base)), set(tracked(repository, head))
    for path, locations in patch_locations(patch).items():
        if not path.endswith(".py") or path not in head_paths:
            continue
        before = _parse(read(repository, base, path)) if path in base_paths else []
        code = read(repository, head, path)
        after = _parse(code)
        if before is None or after is None:
            continue
        for profile, (version, config_line) in profiles.items():
            conditions = spec.profiles[profile].conditions
            previous = {name for name, _, _ in _named_imports(before, conditions, spec.package)}
            revision = revisions[version]
            required = list(_named_imports(after, conditions, spec.package))
            for (module, member), line, header in required:
                if locations.get(line) != "changed_line":
                    line = header
                identity = path, profile, module, member
                if locations.get(line) != "changed_line" or (module, member) in previous or identity in reported:
                    continue
                old = surface(profile, module, possible=True)
                if old is None or member in old[2] or f"{module}.{member}" in modules(revision):
                    continue
                for other, (compatible, other_line) in profiles.items():
                    if revisions[compatible] == revision:
                        continue
                    newer = surface(other, module, possible=False)
                    if newer is None or member not in newer[2]:
                        continue
                    declared = surface(profile, module, possible=False)
                    neighbors = sorted({name for (provider, name), _, start in required
                                        if start == header and provider == module and declared and name in declared[2]})
                    candidates.append(VersionedImportCandidate(
                        profile=profile, dependency_repository=dependency, dependency_revision=revision,
                        version=version, compatible_version=compatible, module=module, member=member,
                        config_path=spec.config_path, config_line=config_line, anchor_path=path, line=line,
                        present_members=neighbors,
                    ))
                    reported.add(identity)
                    excerpt(repository, head, "head", path, code, max(1, line - 2), line + 2, path)
                    for pin_line in (config_line, other_line):
                        excerpt(repository, head, "head", spec.config_path, config,
                                max(1, pin_line - 5), pin_line, path)
                    excerpt(dependency, revision, "dependency", old[0], old[1], 1, 45, path)
                    export_line = newer[2][member]
                    excerpt(dependency, revisions[compatible], "dependency", newer[0], newer[1],
                            max(1, export_line - 5), export_line + 5, path)
                    break
                if len(candidates) == spec.max_candidates:
                    return candidates, list(excerpts.values())
    return candidates, list(excerpts.values())


def _requirement_pins(code):
    """Read unique, unconditional exact pins from a requirements file."""
    rows = defaultdict(list)
    for number, line in enumerate(code.splitlines(), 1):
        requirement = re.split(r"\s+#", line.strip(), maxsplit=1)[0]
        if not (name := re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)):
            continue
        pin = re.fullmatch(r"\s*==\s*([A-Za-z0-9][A-Za-z0-9.!+_-]*)\s*", requirement[name.end():])
        rows[_distribution(name.group())].append((pin.group(1), number) if pin else None)
    return {name: values[0] for name, values in rows.items() if len(values) == 1 and values[0] is not None}


def _distribution(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _parent_of_removed_module(revision, module, bindings, modules, paths):
    parent, _, leaf = module.rpartition(".")
    if not parent or module in modules(revision):
        return None
    package = bindings(revision, parent, (), True)
    if package is None:
        return None
    path, code, exports = package
    if (not path.endswith("/__init__.py") or leaf in exports
            or any(marker in code for marker in ("__path__", "sys.modules", "extend_path"))):
        return None
    # A namespace directory, stub, or compiled module could supply the original name.
    prefix = path.removesuffix("__init__.py") + leaf
    if any(file.startswith((prefix + ".", prefix + "/")) for file in paths(revision)):
        return None
    return package


def discover_requirement_imports(patch, repository, base, head, spec, *, tracked, read, resolve):
    """Find dependency pin changes that break an unchanged, exactly pinned consumer."""
    anchor = spec.config_path
    locations = patch_locations(patch).get(anchor)
    if not locations or any(anchor not in tracked(repository, revision) for revision in (base, head)):
        return [], []
    base_config, head_config = (read(repository, revision, anchor) for revision in (base, head))
    previous, current = _requirement_pins(base_config), _requirement_pins(head_config)
    distribution = _distribution(spec.distribution)
    if distribution not in previous or distribution not in current:
        return [], []
    version, line = current[distribution]
    compatible, base_line = previous[distribution]
    if version == compatible or locations.get(line) != "changed_line":
        return [], []
    dependency = spec.dependency_repository
    if dependency == repository:
        raise ValueError("requirement import checks require an independent provider repository")
    if missing := {version, compatible} - spec.versions.keys():
        raise ValueError(f"no provider revision declared for: {', '.join(sorted(missing))}")
    before, after = (resolve(dependency, spec.versions[pin]) for pin in (compatible, version))
    if before == after:
        return [], []

    bindings, modules, paths = _binding_reader(dependency, tracked, read)
    candidates, sources = [], {}
    reported = set()

    def add(repo, revision, role, path, code, start, end):
        key = repo, revision, role, path, start, end
        if key not in sources:
            sources[key] = _excerpt(repo, revision, role, path, code, start, end, anchor)

    for consumer in spec.consumers:
        name = _distribution(consumer.distribution)
        if name not in previous or name not in current:
            continue
        old_pin, old_consumer_line = previous[name]
        pin, consumer_line = current[name]
        if old_pin != pin:
            continue
        if pin not in consumer.revisions:
            raise ValueError(f"no consumer revision declared for {name}=={pin}")
        consumer_revision = resolve(consumer.repository, consumer.revisions[pin])
        for path in consumer.paths:
            code = read(consumer.repository, consumer_revision, path)
            body = _parse(code)
            if body is None:
                continue
            for (module, member), import_line, _ in _named_imports(body, {}, spec.package):
                identity = consumer.repository, consumer_revision, module, member
                module_identity = consumer.repository, consumer_revision, module, None
                if identity in reported or module_identity in reported:
                    continue
                old = bindings(before, module, (), False)
                if old is None or member not in old[2]:
                    continue
                new = bindings(after, module, (), True)
                removed_module = new is None
                if removed_module:
                    new = _parent_of_removed_module(after, module, bindings, modules, paths)
                    if new is None:
                        continue
                elif member in new[2] or f"{module}.{member}" in modules(after):
                    continue
                reported.add(module_identity if removed_module else identity)
                candidates.append(VersionedImportCandidate(
                    profile=spec.profile, dependency_repository=dependency, dependency_revision=after,
                    version=version, compatible_version=compatible, module=module, member=member,
                    config_path=anchor, config_line=line, anchor_path=anchor, line=line,
                    consumer=PinnedImportSite(repository=consumer.repository, revision=consumer_revision,
                                              path=path, line=import_line),
                    missing_module=removed_module,
                ))
                for revision, role, config, provider_line, importer_line in (
                    (base, "base", base_config, base_line, old_consumer_line),
                    (head, "head", head_config, line, consumer_line),
                ):
                    for pin_line in (provider_line, importer_line):
                        add(repository, revision, role, anchor, config, pin_line, pin_line)
                add(consumer.repository, consumer_revision, "dependency",
                    path, code, max(1, import_line - 3), import_line + 3)
                export_line = old[2][member]
                add(dependency, before, "dependency", old[0], old[1], max(1, export_line - 2), export_line + 2)
                add(dependency, after, "dependency", new[0], new[1], 1, 40)
                if len(candidates) == spec.max_candidates:
                    return candidates, list(sources.values())
    return candidates, list(sources.values())
