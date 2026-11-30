"""Build review inputs from complete Git file sections and hunks."""

from collections.abc import Callable
import json
import re

from marshal_core.review_patch_locations import patch_file_paths


def review_input(patch: str, context: str) -> str:
    return json.dumps({"patch": patch, "related_source": context}, ensure_ascii=False)


def file_sections(diff: str) -> list[str]:
    if not diff.startswith("diff --git "):
        raise ValueError("file and hunk scopes require a Git diff beginning with a file header")
    return [section for section in re.split(r"(?m)(?=^diff --git )", diff) if section]


def hunk_units(
    diff: str, context: str, max_input_chars: int, *,
    context_for_patch: Callable[[str], str] | None = None,
) -> list[str]:
    """Pack whole hunks in order, retaining their file headers and line coordinates."""
    units = []
    current = ""

    def fits(patch: str) -> bool:
        related = context_for_patch(patch) if context_for_patch is not None else context
        return len(review_input(patch, related)) <= max_input_chars

    for section in file_sections(diff):
        header, *hunks = re.split(r"(?m)(?=^@@ -\d+)", section)
        if not hunks:
            header, hunks = "", [section]
        include_header = True
        for hunk in hunks:
            addition = (header if include_header else "") + hunk
            if not fits(current + addition):
                if current:
                    units.append(current)
                current = header + hunk
                if not fits(current):
                    raise ValueError("a single hunk or file section exceeds the configured character limit")
            else:
                current += addition
            include_header = False
    if current:
        units.append(current)
    return units


def reserve_hunk_context(
    units: list[str], max_input_chars: int, max_groups: int, context_for_patch: Callable[[str], str],
) -> list[str]:
    """Use spare groups to split units whose evidence would exceed the character limit."""
    spare = max_groups - len(units)
    planned = []
    for unit in units:
        if spare > 0 and len(review_input(unit, context_for_patch(unit))) > max_input_chars:
            try:
                parts = hunk_units(unit, "", max_input_chars, context_for_patch=context_for_patch)
            except ValueError:
                parts = [unit]
            if len(parts) <= spare + 1:
                planned.extend(parts)
                spare -= len(parts) - 1
                continue
        planned.append(unit)
    return planned


def _is_support_file(path: str) -> bool:
    normalized = path.lower()
    return (normalized.endswith((".md", ".rst", "_test.go"))
            or bool(set(normalized.split("/")) & {"doc", "docs", "test", "tests", "__tests__", "examples"}))


def large_patch_units(diff: str, max_input_chars: int, max_groups: int) -> list[str]:
    """Give implementation files a separate request when the full patch still fits the budget."""
    implementation = []
    support = []
    for section in file_sections(diff):
        paths = patch_file_paths(section)
        group = support if paths and all(map(_is_support_file, paths)) else implementation
        group.append(section)
    if not (implementation and support):
        return hunk_units(diff, "", max_input_chars)

    implementation_units = hunk_units("".join(implementation), "", max_input_chars)
    support_diff = "".join(support)
    support_units = hunk_units(support_diff, "", max_input_chars)
    remaining = max_groups - len(implementation_units)
    if len(support_units) > remaining:
        return hunk_units(diff, "", max_input_chars)
    if len(support_units) > 1 and remaining > len(support_units):
        # Repeated file headers can add bytes. Keep the original plan when a tighter plan needs too many calls.
        target_chars = max(1, max_input_chars * len(support_units) // remaining)
        try:
            smaller_units = hunk_units(support_diff, "", target_chars)
        except ValueError:
            smaller_units = support_units
        if len(smaller_units) <= remaining:
            support_units = smaller_units
    return implementation_units + support_units
