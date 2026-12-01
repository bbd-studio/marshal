"""Check a nominated npm archive's selected entry without extracting or running it."""

from base64 import b64decode, b64encode
from contextlib import contextmanager
import gzip
from hashlib import sha256, sha384, sha512
from hmac import compare_digest
from io import BytesIO
from pathlib import PurePosixPath
import tarfile
from tempfile import SpooledTemporaryFile

from marshal_core.review_js_dependencies import MAX_JS_SOURCE_BYTES, _entry, _json, esm_export_surface


_ARCHIVE_BYTES = 32_000_000
_EXPANDED_BYTES = 128_000_000
_MAX_ENTRIES = 20_000
_MANIFEST_BYTES = 256_000
_DIGEST_SIZES = {"sha1": 20, "sha256": 32, "sha384": 48, "sha512": 64}


class _ExpandedReader:
    def __init__(self, stream):
        self.stream = stream
        self.remaining = _EXPANDED_BYTES

    def read(self, size=-1):
        limit = self.remaining + 1
        data = self.stream.read(limit if size < 0 else min(size, limit))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ValueError("npm archive exceeds the expanded byte limit")
        return data


@contextmanager
def _read_archive(path):
    if not path.is_file():
        raise ValueError("npm archive must be a regular file")
    with path.open("rb") as raw:
        data = raw.read(_ARCHIVE_BYTES + 1)
    if len(data) > _ARCHIVE_BYTES:
        raise ValueError("npm archive exceeds the compressed byte limit")
    with SpooledTemporaryFile(max_size=1_000_000) as contents:
        # Index the bounded tar stream for random reads without extracting entries.
        with gzip.GzipFile(fileobj=BytesIO(data)) as compressed:
            reader = _ExpandedReader(compressed)
            while chunk := reader.read(65536):
                contents.write(chunk)
        contents.seek(0)
        files, members = {}, {}
        with tarfile.open(fileobj=contents, mode="r:") as archive:
            for count, member in enumerate(archive, 1):
                if count > _MAX_ENTRIES:
                    raise ValueError("npm archive exceeds the entry count limit")
                name = PurePosixPath(member.name)
                if name.is_absolute() or ".." in name.parts or "\\" in member.name or name.parts[:1] != ("package",):
                    raise ValueError("npm archive entries must be inside the package directory")
                relative = name.relative_to("package").as_posix()
                if relative in members:
                    raise ValueError("npm archive contains duplicate entry paths")
                members[relative] = member
                files[relative] = "100644" if member.isfile() else "040000" if member.isdir() else "other"
            for name in members:
                for parent in PurePosixPath(name).parents:
                    files.setdefault(parent.as_posix(), "040000")

            def read(name, limit=MAX_JS_SOURCE_BYTES):
                member = members.get(name)
                if member is None or not member.isfile() or member.size > limit:
                    raise ValueError(f"archive entry is unavailable or exceeds the source size limit: {name}")
                with archive.extractfile(member) as source:
                    return source.read().decode()

            manifest = _json(read("package.json", _MANIFEST_BYTES))
            digests = {algorithm().name: algorithm(data).digest() for algorithm in (sha256, sha384, sha512)}
            yield manifest, files, read, digests


def _entry_status(files, path):
    if any(files.get(parent.as_posix()) not in {None, "040000"} for parent in PurePosixPath(path).parents):
        return "unavailable"
    entry = files.get(path)
    if entry == "100644":
        return "present"
    if entry is not None:
        return "unavailable"
    return "missing"


def _check_exports(members, entry, manifest, entries, read):
    if not members:
        return {}
    try:
        surface = esm_export_surface(entry, manifest, entries, read)
    except (ValueError, RecursionError, TypeError, KeyError) as error:
        return {
            "export_checks": [{"member": name, "status": "unavailable"} for name in members],
            "export_gap": str(error),
        }
    if surface.failure is not None:
        return {
            "export_checks": [{"member": name, "status": "link_failed"} for name in members],
            "link_failure": surface.failure.model_dump(mode="json"),
        }
    checks = []
    for name in members:
        row = {"member": name}
        if ambiguous := (surface.ambiguous or {}).get(name):
            row.update(status="ambiguous", bindings=ambiguous.bindings)
        elif name in (surface.unresolved or ()):
            row["status"] = "unavailable"
        else:
            row["status"] = "present" if name in surface.exports else "missing"
        checks.append(row)
    return {"export_checks": checks, **({"export_gap": surface.import_gap} if surface.import_gap else {})}


def _lock_verification(integrity, digests):
    expected = {}
    try:
        for token in integrity.split():
            algorithm, _, value = token.partition("-")
            size = _DIGEST_SIZES[algorithm]
            digest = b64decode(value, validate=True)
            if len(digest) != size or b64encode(digest).decode() != value:
                raise ValueError("invalid digest encoding or size")
            expected.setdefault(algorithm, []).append(digest)
        strongest = max(expected, key=_DIGEST_SIZES.__getitem__)
        actual = digests[strongest]
    except (AttributeError, KeyError, ValueError):
        return {"status": "unavailable", "reason": "unsupported or malformed lockfile integrity"}
    matches = any(compare_digest(actual, digest) for digest in expected[strongest])
    return {
        "status": "matched" if matches else "mismatch",
        "algorithm": strongest, "archive_integrity": strongest + "-" + b64encode(actual).decode(),
    }


def _check_import(provenance, name, members, manifest, entries, read):
    archived_entry = None
    try:
        archived_entry = _entry(manifest, name, provenance["module"])
        status = _entry_status(entries, archived_entry)
        reason = "archive path requires unsupported file resolution" if status == "unavailable" else None
    except ValueError as error:
        status, reason = "unavailable", str(error)
    evidence = {}
    if status == "present":
        evidence = _check_exports(members, archived_entry, manifest, entries, read)
    return {
        **provenance, "archive_entry": archived_entry, "status": status,
        **({"reason": reason} if reason is not None else {}),
        **evidence,
    }


def _check_matching_release(report, manifest, entries, read, digests):
    name, version = manifest.get("name"), manifest.get("version")
    if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
        raise ValueError("npm archive must declare its package name and version")
    checks = []
    for row in report.get("cross_repository", {}).get("checks", []):
        if (row["dependency"], row.get("version")) != (name, version):
            continue
        missing = row.get("missing_entry")
        imports = dict(row.get("archive_imports", {})) if "lock_integrity" in row else {}
        if missing is not None:
            imports[missing["module"]] = missing.get("members", [])
        if not imports:
            continue
        provenance = {"consumer_path": row["consumer_path"], "git_revision": row["revision"]}
        verified = None
        if "lock_integrity" in row:
            verified = _lock_verification(row["lock_integrity"], digests)
            provenance["lock_integrity"] = verified
        for module, members in imports.items():
            origin = {**provenance, "module": module}
            if missing is not None and missing["module"] == module:
                origin["git_entry"] = missing["path"]
            if verified is not None and verified["status"] != "matched":
                checks.append({
                    **origin, "archive_entry": None, "status": "unavailable",
                    "reason": verified.get("reason", "archive bytes do not match the lockfile integrity"),
                })
                continue
            checks.append(_check_import(origin, name, members, manifest, entries, read))
    if not checks:
        raise ValueError("archive name and version do not match an archive check in the review report")
    return {"package": name, "version": version, "archive_sha256": digests["sha256"].hex(), "checks": checks}


def check_package_entry(report, archive):
    """Use the matching archive's own Node ESM map and export surfaces."""
    with _read_archive(archive) as (manifest, entries, read, digests):
        return _check_matching_release(report, manifest, entries, read, digests)
