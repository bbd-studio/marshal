"""Identify head-side lines shown in a unified patch."""

import ast
import re


_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _path(header: str) -> str | None:
    path = header.split("\t", 1)[0]
    if path.startswith('"'):
        try:
            path = ast.literal_eval(f"b{path}").decode("utf-8")
        except (AttributeError, SyntaxError, UnicodeError, ValueError):
            return None
    return path


def _same_path(header: str) -> str | None:
    # A non-renamed path has equally long spellings in the two Git header slots.
    middle = len(header) // 2
    if header[middle : middle + 1] != " ":
        return None
    before, after = _path(header[:middle]), _path(header[middle + 1 :])
    if before and after:
        if before == after:
            return after
        if before.startswith("a/") and after.startswith("b/") and before[2:] == after[2:]:
            return after[2:]
    return None


def _scan_patch(
    patch: str, deletion_anchors: dict[str, set[int]] | None = None,
) -> tuple[dict[str, dict[int, str]], set[str]]:
    by_file: dict[str, dict[int, str]] = {}
    paths: set[str] = set()
    current: dict[int, str] | None = None
    current_path = None
    left = right = line_number = 0
    git_prefix: bool | None = None
    before_path = None
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            current = None
            current_path = None
            left = right = 0
            git_prefix = line[11:].startswith(("a/", '"a/'))
            before_path = None
            if path := _same_path(line[11:]):
                paths.add(path)
        elif left or right:
            marker = line[:1]
            if marker not in {" ", "-", "+"}:
                continue
            if marker == "-" and left and current_path is not None and deletion_anchors is not None:
                deletion_anchors.setdefault(current_path, set()).add(line_number)
            if marker in {" ", "-"} and left:
                left -= 1
            if marker in {" ", "+"} and right:
                if current is not None:
                    current[line_number] = "changed_line" if marker == "+" else "context_line"
                line_number += 1
                right -= 1
        elif line.startswith("--- "):
            before_path = _path(line[4:])
        elif line.startswith("+++ "):
            path = _path(line[4:])
            prefixed = git_prefix if git_prefix is not None else (
                before_path is not None and (before_path.startswith("a/") or before_path == "/dev/null")
            )
            if before_path and before_path != "/dev/null":
                paths.add(before_path.removeprefix("a/") if prefixed else before_path)
            if path and path != "/dev/null":
                head_path = path.removeprefix("b/") if prefixed else path
                paths.add(head_path)
                current = by_file.setdefault(head_path, {})
                current_path = head_path
            else:
                current = None
                current_path = None
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            if path := _path(line.split(" ", 2)[2]):
                paths.add(path)
        else:
            hunk = _HUNK.match(line)
            if hunk:
                before, number, after = hunk.groups()
                left, right = int(before or "1"), int(after or "1")
                # A zero-length head range names the line before the deletion boundary.
                line_number = int(number) + (right == 0)
    return by_file, paths


def patch_locations(patch: str) -> dict[str, dict[int, str]]:
    """Index lines in head hunks and retain files with empty hunks."""
    return _scan_patch(patch)[0]


def patch_deletion_anchors(patch: str) -> dict[str, set[int]]:
    """Return the next head-side line at each deletion boundary."""
    anchors: dict[str, set[int]] = {}
    _scan_patch(patch, anchors)
    return anchors


def patch_file_paths(patch: str) -> set[str]:
    """Return both revision paths, including rename and mode-only sections."""
    return _scan_patch(patch)[1]


def patch_location_status(index: dict[str, dict[int, str]], file: str, line: int | None) -> str:
    if line is None:
        return "no_line"
    if file not in index:
        return "file_outside_patch"
    return index[file].get(line, "line_outside_hunks")
