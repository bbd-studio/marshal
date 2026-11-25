"""Compare required Python imports against dependency pins across build profiles."""

import ast
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator
from yaml.nodes import MappingNode, ScalarNode

from marshal_core.review_api import ReviewSourceExcerpt, VersionedImportCandidate, _validate_paths
from marshal_core.review_import_context import _module, _required_imports
from marshal_core.review_import_exports import _export_bindings
from marshal_core.review_patch_locations import patch_locations


class DependencyImportProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version_path: list[str] = Field(min_length=1)
    conditions: dict[str, bool] = Field(default_factory=dict)


class DependencyImportSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    config_path: str
    dependency_repository: str = Field(pattern=r"^\S+$")
    package: str = Field(pattern=r"^[a-zA-Z_]\w*(\.[a-zA-Z_]\w*)*$")
    versions: dict[str, str] = Field(min_length=2)
    profiles: dict[str, DependencyImportProfile] = Field(min_length=2)
    max_candidates: int = Field(default=20, ge=1, le=200)

    @field_validator("config_path")
    @classmethod
    def validate_config_path(cls, path):
        _validate_paths([path])
        return path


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

    @lru_cache
    def modules(revision):
        index = defaultdict(list)
        for path in tracked(dependency, revision):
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

    def surface(profile, module, possible):
        version, _ = profiles[profile]
        conditions = tuple(sorted(spec.profiles[profile].conditions.items()))
        return bindings(revisions[version], module, conditions, possible)

    candidates, excerpts = [], {}
    reported = set()

    def excerpt(repo, revision, role, path, code, start, end, anchor):
        snippet = "".join(code.splitlines(keepends=True)[start - 1:end])
        key = repo, revision, role, path, start, end, anchor
        excerpts[key] = ReviewSourceExcerpt(
            repository=repo, revision=revision, role=role, path=path, start_line=start,
            text=snippet, sha256=sha256(snippet.encode()).hexdigest(), paths=[anchor],
        )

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
            for (module, member), line, header in _named_imports(after, conditions, spec.package):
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
                    candidates.append(VersionedImportCandidate(
                        profile=profile, dependency_repository=dependency, dependency_revision=revision,
                        version=version, compatible_version=compatible, module=module, member=member,
                        config_path=spec.config_path, config_line=config_line, anchor_path=path, line=line,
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
