"""Read exact registry versions from a pinned Yarn workspace lockfile."""

from functools import lru_cache
import re

import yaml


YARN_LOCK_MAX_BYTES = 2_000_000
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z")
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _fields(node):
    if not isinstance(node, yaml.MappingNode):
        raise ValueError("Yarn lock entry must be a mapping")
    result = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or key.value in result:
            raise ValueError("ambiguous Yarn lock mapping keys")
        result[key.value] = key, value
    return result


def _scalar(fields, key):
    value = fields.get(key, (None, None))[1]
    return value.value if isinstance(value, yaml.ScalarNode) else None


@lru_cache(maxsize=2)
def _lock_entries(text):
    if len(text.encode()) > YARN_LOCK_MAX_BYTES:
        raise ValueError("Yarn lock exceeds the configured size limit")
    try:
        fields = _fields(yaml.compose(text, Loader=_LOADER))
    except (yaml.YAMLError, RecursionError) as error:
        raise ValueError("Yarn lock is not valid YAML") from error
    metadata = fields.pop("__metadata", (None, None))[1]
    if metadata is None or _scalar(_fields(metadata), "version") not in {"8", "10"}:
        raise ValueError("only Yarn lockfile formats 8 and 10 are supported")
    entries = {}
    for key, value in fields.values():
        for descriptor in key.value.split(", "):
            if descriptor in entries:
                raise ValueError("ambiguous duplicate Yarn lock descriptor")
            entries[descriptor] = key, value
    return entries


def yarn_registry_pin(text, *, workspace, owner, package, declaration):
    """Resolve a direct workspace declaration to the same package's exact npm release."""
    entries = _lock_entries(text)
    workspace_ref = f"{workspace}@workspace:{owner}"
    if workspace_ref not in entries:
        raise ValueError("Yarn lock has no matching workspace importer")
    importer = _fields(entries[workspace_ref][1])
    if _scalar(importer, "resolution") != workspace_ref:
        raise ValueError("Yarn lock workspace resolution does not match its manifest")
    dependencies = importer.get("dependencies", (None, None))[1]
    requested = f"npm:{declaration.removeprefix('npm:')}"
    if dependencies is None or _scalar(_fields(dependencies), package) != requested:
        raise ValueError("Yarn lock workspace dependency does not match package.json")
    descriptor = f"{package}@{requested}"
    if descriptor not in entries:
        raise ValueError("direct dependency descriptor is absent from Yarn lock")
    key, node = entries[descriptor]
    entry = _fields(node)
    version = _scalar(entry, "version")
    if (version is None or not _VERSION.fullmatch(version)
            or _scalar(entry, "resolution") != f"{package}@npm:{version}"):
        raise ValueError("Yarn lock does not resolve the same package to an exact npm version")
    declared_version = declaration.removeprefix("npm:")
    if _VERSION.fullmatch(declared_version) and declared_version != version:
        raise ValueError("Yarn lock version does not match the exact declaration")
    return version, key.start_mark.line + 1
