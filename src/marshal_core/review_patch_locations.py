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


def patch_locations(patch: str) -> dict[str, dict[int, str]]:
    """Index lines in head hunks and retain files with empty hunks."""
    by_file: dict[str, dict[int, str]] = {}
    current: dict[int, str] | None = None
    left = right = line_number = 0
    git_prefix: bool | None = None
    before_path = None
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            current = None
            left = right = 0
            git_prefix = line[11:].startswith(("a/", '"a/'))
            before_path = None
        elif left or right:
            marker = line[:1]
            if marker not in {" ", "-", "+"}:
                continue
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
            if path and path != "/dev/null":
                current = by_file.setdefault(path.removeprefix("b/") if prefixed else path, {})
            else:
                current = None
        else:
            hunk = _HUNK.match(line)
            if hunk:
                before, number, after = hunk.groups()
                left, right = int(before or "1"), int(after or "1")
                line_number = int(number)
    return by_file


def patch_location_status(index: dict[str, dict[int, str]], file: str, line: int | None) -> str:
    if line is None:
        return "no_line"
    if file not in index:
        return "file_outside_patch"
    return index[file].get(line, "line_outside_hunks")
