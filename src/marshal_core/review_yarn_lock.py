"""Read exact registry versions from a pinned Yarn workspace lockfile."""

import csv
from functools import lru_cache
import json
import re
from urllib.parse import unquote, urlsplit

import yaml


YARN_LOCK_MAX_BYTES = 2_000_000
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z")
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_CLASSIC_FIELD = re.compile(r'^  (version|resolved|integrity)\s+("(?:[^"\\]|\\.)*"|\S+)\s*$')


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
    _, node = entries[descriptor]
    entry = _fields(node)
    version = _scalar(entry, "version")
    if (version is None or not _VERSION.fullmatch(version)
            or _scalar(entry, "resolution") != f"{package}@npm:{version}"):
        raise ValueError("Yarn lock does not resolve the same package to an exact npm version")
    declared_version = declaration.removeprefix("npm:")
    if _VERSION.fullmatch(declared_version) and declared_version != version:
        raise ValueError("Yarn lock version does not match the exact declaration")
    return version, entry["version"][1].start_mark.line + 1


@lru_cache(maxsize=2)
def _classic_entries(text):
    if len(text.encode()) > YARN_LOCK_MAX_BYTES:
        raise ValueError("Yarn lock exceeds the configured size limit")
    entries = {}
    fields = None
    for number, line in enumerate(text.splitlines(), 1):
        if not line or line.startswith("#"):
            continue
        if not line[0].isspace():
            if not line.endswith(":"):
                raise ValueError("invalid Yarn classic lock descriptor")
            try:
                [descriptors] = csv.reader([line[:-1]], skipinitialspace=True, strict=True)
            except csv.Error as error:
                raise ValueError("invalid Yarn classic lock descriptor") from error
            fields = {}
            for descriptor in descriptors:
                if not descriptor or descriptor in entries:
                    raise ValueError("ambiguous duplicate Yarn classic lock descriptor")
                entries[descriptor] = fields
            continue
        match = _CLASSIC_FIELD.match(line)
        if match is not None and fields is not None:
            key, token = match.groups()
            if key in fields:
                raise ValueError("ambiguous duplicate Yarn classic lock field")
            fields[key] = (json.loads(token) if token.startswith('"') else token, number)
    return entries


def yarn_classic_registry_pin(text, *, package, declaration):
    """Resolve the direct descriptor in a v1 lock and retain its optional archive integrity."""
    if "# yarn lockfile v1" not in text.splitlines()[:5]:
        raise ValueError("missing Yarn classic lockfile marker")
    entry = _classic_entries(text).get(f"{package}@{declaration}", {})
    version, line = entry.get("version", (None, None))
    if version is None or not _VERSION.fullmatch(version):
        raise ValueError("Yarn classic lock does not resolve the direct descriptor to an exact version")
    locator = urlsplit(entry.get("resolved", ("", None))[0])
    archive_suffix = f"/-/{package.rsplit('/', 1)[-1]}-{version}.tgz"
    if locator.scheme != "https" or not locator.hostname or locator.username or locator.password or (
        not unquote(locator.path).endswith(archive_suffix)
    ):
        raise ValueError("Yarn classic lock does not identify an HTTPS npm archive for the exact version")
    return version, line, entry.get("integrity", (None, None))[0]
