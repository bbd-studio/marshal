"""Lossless binary header inventories for optional review transport."""

from dataclasses import dataclass
from hashlib import sha256
import json
import re

from marshal_core.review_patch_units import file_sections, review_input


@dataclass(frozen=True)
class BinaryHeader:
    section: int
    path: str
    index: str
    mode_change: str | None = None

    def render(self) -> str:
        old = f"a/{self.path}"
        new = f"b/{self.path}"
        mode_line = f"{self.mode_change}\n" if self.mode_change else ""
        from_file = "/dev/null" if mode_line.startswith("new file mode ") else old
        to_file = "/dev/null" if mode_line.startswith("deleted file mode ") else new
        return (f"diff --git {old} {new}\n{mode_line}index {self.index}\n"
                f"Binary files {from_file} and {to_file} differ\n")


_HEADER = re.compile(
    r"diff --git a/(?P<path>[^\r\n]+) b/(?P=path)\n"
    r"(?:(?P<mode>(?:new|deleted) file mode [0-7]{6})\n)?"
    r"index (?P<index>[a-f0-9]+\.\.[a-f0-9]+(?: [0-7]{6})?)\n"
    r"Binary files [^\r\n]+ differ\n"
)
_FORMAT = "git_binary_headers_v1"
_COLUMNS = ["zero_based_file_section", "path", "index", "mode_change"]


def compact_binary_sections(diff: str) -> tuple[str, list[BinaryHeader]]:
    if not diff.startswith("diff --git "):
        return diff, []
    text = []
    inventory = []
    for index, section in enumerate(file_sections(diff)):
        match = _HEADER.fullmatch(section)
        if match is not None:
            row = BinaryHeader(index, match["path"], match["index"], match["mode"])
            if row.render() == section:
                inventory.append(row)
                continue
        text.append(section)
    return "".join(text), inventory


def restore_binary_sections(text: str, inventory: list[BinaryHeader]) -> str:
    text_sections = file_sections(text) if text else []
    indexed = {row.section: row.render() for row in inventory}
    size = len(inventory) + len(text_sections)
    if len(indexed) != len(inventory) or any(not 0 <= index < size for index in indexed):
        raise ValueError("binary inventory contains invalid section indices")
    sections = iter(text_sections)
    return "".join(indexed[i] if i in indexed else next(sections) for i in range(size))


def binary_header_request(patch: str, context: str) -> tuple[str, int] | None:
    text, headers = compact_binary_sections(patch)
    if not headers:
        return None
    manifest = {
        "format": _FORMAT, "columns": _COLUMNS, "original_patch_sha256": sha256(patch.encode()).hexdigest(),
        "rows": [[r.section, r.path, r.index, r.mode_change] for r in headers],
    }
    return json.dumps({"patch": text, "related_source": context, "binary_header_inventory": manifest},
                      ensure_ascii=False, separators=(",", ":")), len(headers)


def prepare_review_input(patch: str, context: str, *, compact: bool) -> tuple[str, int]:
    full = review_input(patch, context)
    candidate = binary_header_request(patch, context) if compact else None
    return candidate if candidate is not None and len(candidate[0]) < len(full) else (full, 0)


def original_request_patch(payload: dict) -> str:
    patch = payload["patch"]
    manifest = payload.get("binary_header_inventory")
    if manifest is None:
        return patch
    if manifest["format"] != _FORMAT or manifest["columns"] != _COLUMNS:
        raise ValueError("unrecognized binary header inventory")
    restored = restore_binary_sections(patch, [BinaryHeader(*row) for row in manifest["rows"]])
    if sha256(restored.encode()).hexdigest() != manifest["original_patch_sha256"]:
        raise ValueError("binary inventory does not restore the recorded patch")
    return restored
