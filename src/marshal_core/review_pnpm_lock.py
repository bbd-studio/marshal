"""Read a direct registry dependency from pnpm v9 without resolving or installing it."""

from functools import lru_cache
import re

from yaml import SafeLoader, YAMLError, compose
from yaml.nodes import MappingNode, ScalarNode

try:
    from yaml import CSafeLoader as _Loader
except ImportError:
    _Loader = SafeLoader

PNPM_LOCK_BYTES = 6_000_000


@lru_cache(maxsize=2)
def _lock(text):
    if len(text.encode()) > PNPM_LOCK_BYTES:
        raise ValueError("pnpm lockfile exceeds the source size limit")
    try:
        return compose(text, Loader=_Loader)
    except YAMLError as error:
        raise ValueError("invalid pnpm lockfile") from error


def _field(node, name):
    if not isinstance(node, MappingNode):
        raise ValueError("invalid pnpm lockfile mapping")
    entries = [(key, value) for key, value in node.value
               if isinstance(key, ScalarNode) and key.value == name]
    if len(entries) != 1:
        raise ValueError(f"pnpm lockfile requires an unambiguous {name} entry")
    return entries[0][1]


def _scalar(node):
    if not isinstance(node, ScalarNode):
        raise ValueError("expected a pnpm lockfile scalar")
    return node.value


def _registry_version(resolved):
    match = re.match(r"[0-9][^()]*", resolved)
    if not match or "(patch_hash=" in resolved:
        raise ValueError("pnpm importer does not select an unpatched registry release")
    depth = 0
    for char in resolved[match.end():]:
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif not depth:
            raise ValueError("invalid pnpm peer suffix")
    if depth:
        raise ValueError("unclosed pnpm peer suffix")
    return match[0]


def pnpm_registry_pin(text, *, owner, package, declaration, sections):
    lock = _lock(text)
    if _scalar(_field(lock, "lockfileVersion")) != "9.0":
        raise ValueError("only pnpm lockfile v9 is supported")
    importer = _field(_field(lock, "importers"), owner)
    pins = []
    for section in sections:
        record = _field(_field(importer, section), package)
        if _scalar(_field(record, "specifier")) != declaration:
            raise ValueError("pnpm importer does not match package.json")
        pins.append(_registry_version(_scalar(_field(record, "version"))))
    if not pins or len(set(pins)) != 1:
        raise ValueError("pnpm importer must resolve one unambiguous version")
    version = pins[0]
    if declaration.startswith("catalog:"):
        catalog = declaration.removeprefix("catalog:") or "default"
        entry = _field(_field(_field(lock, "catalogs"), catalog), package)
        if _scalar(_field(entry, "version")) != version:
            raise ValueError("pnpm catalog does not match the importer")
        declaration = _scalar(_field(entry, "specifier"))
    package_entry = _field(_field(lock, "packages"), f"{package}@{version}")
    integrity = _field(_field(package_entry, "resolution"), "integrity")
    return version, integrity.start_mark.line + 1, _scalar(integrity), declaration
