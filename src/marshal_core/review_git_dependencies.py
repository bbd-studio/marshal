"""Connect changed imports and project-declared pins to local dependency Git trees."""

from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
import re

import yaml
from yaml.nodes import MappingNode, ScalarNode

from marshal_core.review_dependency_profiles import DependencyImportSpec, _named_imports, _parse, discover_dependency_imports
from marshal_core.review_evidence import _git
from marshal_core.review_patch_locations import patch_locations


_TAG = re.compile(r"v?[0-9]+(?:\.[0-9]+)+(?:[a-zA-Z0-9.+-]*)\Z")
_HASH = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_YAML_SUFFIXES = (".yml", ".yaml")


def dependency_tags(checkout):
    tags = _git(checkout, "for-each-ref", "--sort=-version:refname", "--count=24",
                "--format=%(refname:strip=2)", "refs/tags").splitlines()
    return [tag for tag in tags if _TAG.fullmatch(tag)][:8]


def dependency_commit(checkout, reference):
    if _HASH.fullmatch(reference):
        refs = (reference,)
    elif _TAG.fullmatch(reference):
        alternative = reference[1:] if reference.startswith("v") else "v" + reference
        refs = (f"refs/tags/{reference}", f"refs/tags/{alternative}")
    else:
        return None
    commits = set()
    for ref in refs:
        try:
            commits.add(_git(checkout, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").strip())
        except ValueError:
            continue
    return next(iter(commits)) if len(commits) == 1 else None


def _mapping_pins(node, package, path=(), seen=None):
    if seen is None:
        seen = set()
    if not isinstance(node, MappingNode) or id(node) in seen or len(path) == 12:
        return
    seen.add(id(node))
    counts = defaultdict(int)
    for key, _ in node.value:
        if isinstance(key, ScalarNode):
            counts[key.value] += 1
    for key, value in node.value:
        if not isinstance(key, ScalarNode) or counts[key.value] != 1:
            continue
        name = key.value
        keys = (*path, name)
        if isinstance(value, MappingNode):
            yield from _mapping_pins(value, package, keys, seen)
        elif (isinstance(value, ScalarNode) and value.tag == "tag:yaml.org,2002:str"
              and (_TAG.fullmatch(value.value) or _HASH.fullmatch(value.value))
              and (name in {f"{package}_ref", f"{package}_version", f"{package}_revision"}
                   or (package in path and name in {"ref", "version", "revision"}))):
            yield keys, value.value


def _yaml_paths(checkout, commit, package, changed):
    yield from (path for path in changed if path.endswith(_YAML_SUFFIXES))
    files = _git(checkout, "grep", "-l", "-z", "-I", "-F", "-e", f"{package}_ref",
                 "-e", f"{package}_version", "-e", f"{package}_revision", "-e", f"{package}:",
                 commit, "--", "*.yml", "*.yaml", allow_no_match=True)
    for file in files.split("\0"):
        path = file.removeprefix(f"{commit}:")
        if path and path not in changed:
            yield path


def discover_git_dependency_imports(checkout, sources, patch, base, head):
    """Infer a profile scan from source access, named imports, and tracked YAML."""
    locations = patch_locations(patch)
    checkouts = {"local": checkout, **sources}

    @lru_cache
    def tracked(repo, commit):
        return _git(checkouts[repo], "ls-tree", "-r", "--name-only", "-z", commit).split("\0")

    @lru_cache
    def read(repo, commit, path):
        target = f"{commit}:{path}"
        if int(_git(checkouts[repo], "cat-file", "-s", target)) > 256_000:
            raise ValueError(f"dependency evidence source exceeds the size limit: {path}")
        return _git(checkouts[repo], "show", target)

    def imports_changed(package):
        for path, lines in locations.items():
            if not path.endswith(".py"):
                continue
            try:
                body = _parse(read("local", head, path))
            except ValueError:
                continue
            if body and any(
                lines.get(line) == "changed_line" or lines.get(header) == "changed_line"
                for _, line, header in _named_imports(body, {}, package)
            ):
                return True
        return False

    candidates, excerpts, unavailable = [], {}, []
    for package, dependency in sources.items():
        if not imports_changed(package):
            continue
        try:
            files = list(dict.fromkeys(_yaml_paths(checkout, head, package, locations)))[:16]
        except ValueError as error:
            unavailable.append({"dependency": package, "error": str(error)})
            files = [path for path in locations if path.endswith(_YAML_SUFFIXES)][:16]
        for file in files:
            try:
                node = yaml.compose(read("local", head, file), Loader=yaml.SafeLoader)
                pins = list(_mapping_pins(node, package))
                versions = {pin: revision for pin in sorted({pin for _, pin in pins})
                            if (revision := dependency_commit(dependency, pin))}
                if len(set(versions.values())) < 2:
                    continue
                profiles = {"/".join(path[:-1]) or path[-1]: {"version_path": list(path)}
                            for path, pin in pins if pin in versions}
                if len(profiles) < 2:
                    continue
                spec = DependencyImportSpec.model_validate({
                    "config_path": file, "dependency_repository": package, "package": package,
                    "versions": versions, "profiles": profiles, "max_candidates": 12,
                })
                found, snippets = discover_dependency_imports(
                    patch, "local", base, head, spec, tracked=tracked, read=read, resolve=lambda repo, commit: commit,
                )
            except (ValueError, yaml.YAMLError, RecursionError) as error:
                unavailable.append({"dependency": package, "path": file, "error": str(error)})
                continue
            candidates.extend(found)
            for source in snippets:
                key = source.repository, source.revision, source.path, source.start_line, source.sha256, tuple(source.paths)
                excerpts[key] = source
    return candidates, list(excerpts.values()), unavailable


def find_dependency_source(checkout, commit, term, limit):
    matches = _git(checkout, "grep", "-n", "-z", "-I", "-F", "-m", "1", "-e", term, commit,
                   "--", "*.py", "*.md", "*.rst", allow_no_match=True)
    prefix = commit + ":"
    sources = []
    for entry in matches.split("\n"):
        parts = entry.split("\0", 2)
        if len(parts) != 3 or not parts[0].startswith(prefix) or not parts[1].isdigit():
            continue
        path, line = parts[0].removeprefix(prefix), int(parts[1])
        target = f"{commit}:{path}"
        if int(_git(checkout, "cat-file", "-s", target)) > 256_000:
            continue
        lines = _git(checkout, "show", target).splitlines(keepends=True)
        start = max(1, line - 6)
        text = "".join(lines[start - 1:line + 18])[:2600]
        if len(text) + len(path) + 100 > limit:
            continue
        sources.append((path, start, text, sha256(text.encode()).hexdigest()))
        limit -= len(text) + len(path) + 100
        if len(sources) == 3:
            break
    return sources
