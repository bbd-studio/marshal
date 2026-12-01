"""Build review inputs from complete Git file sections and hunks."""

from collections.abc import Callable
from functools import partial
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
    prefer_whole_files: bool = False,
) -> list[str]:
    """Pack whole hunks in order, retaining their file headers and line coordinates."""
    units = []
    current = ""

    def fits(patch: str) -> bool:
        related = context_for_patch(patch) if context_for_patch is not None else context
        return len(review_input(patch, related)) <= max_input_chars

    for section in file_sections(diff):
        if prefer_whole_files:
            if fits(current + section):
                current += section
                continue
            if current and fits(section):
                units.append(current)
                current = section
                continue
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


def plan_hunk_review(
    diff: str, max_input_chars: int, max_groups: int, *,
    context_for_patch: Callable[[str], str],
    required_context: Callable[[str], str] | None = None,
    separate_support_files: bool = False,
) -> tuple[list[str], bool]:
    """Plan complete hunks, allowing callers to fit optional evidence afterward."""
    def plan(render, *, prefer_whole_files):
        if separate_support_files and not render(diff):
            return large_patch_units(diff, max_input_chars, max_groups, prefer_whole_files=prefer_whole_files)
        return hunk_units(
            diff, "", max_input_chars, context_for_patch=render, prefer_whole_files=prefer_whole_files,
        )

    def fit_groups(render):
        try:
            preferred = plan(render, prefer_whole_files=True)
        except ValueError:
            pass
        else:
            if len(preferred) <= max_groups:
                return preferred
        return plan(render, prefer_whole_files=False)

    if required_context is None:
        return fit_groups(context_for_patch), False
    try:
        units = fit_groups(context_for_patch)
    except ValueError:
        pass
    else:
        if len(units) <= max_groups:
            return units, False
    return fit_groups(required_context), True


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


def split_change_inventory(unit, changed_paths, max_chars=5500):
    """Summarize changes outside the current unit, prioritizing implementation paths."""
    outside = changed_paths - patch_file_paths(unit)
    if not outside:
        return "", 0
    selected = []
    count = 0
    for path in sorted(outside, key=lambda path: (_is_support_file(path), path)):
        length = len(path) + 1
        if count + length > max_chars:
            break
        selected.append(path)
        count += length
    text = (
        f"Whole-patch inventory: {len(outside)} paths change outside this review unit. "
        f"The following {len(selected)} entries list paths, not their contents. "
        "Some files are divided into multiple units. Check the relevant implementation "
        "before asserting that a declaration, callable, migration, or test target is absent "
        "from the full change. Findings must be supported by the actual source in this review.\n"
        + "\n".join(selected)
    )
    return text, len(selected)


def large_patch_units(
    diff: str, max_input_chars: int, max_groups: int, *, prefer_whole_files: bool = False,
) -> list[str]:
    """Give implementation files a separate request when the full patch still fits the budget."""
    implementation = []
    support = []
    for section in file_sections(diff):
        paths = patch_file_paths(section)
        group = support if paths and all(map(_is_support_file, paths)) else implementation
        group.append(section)
    pack = partial(hunk_units, context="", prefer_whole_files=prefer_whole_files)
    if not (implementation and support):
        return pack(diff, max_input_chars=max_input_chars)

    implementation_units = pack("".join(implementation), max_input_chars=max_input_chars)
    support_diff = "".join(support)
    support_units = pack(support_diff, max_input_chars=max_input_chars)
    remaining = max_groups - len(implementation_units)
    if len(support_units) > remaining:
        return pack(diff, max_input_chars=max_input_chars)
    if len(support_units) > 1 and remaining > len(support_units):
        # Repeated file headers can add bytes. Keep the original plan when a tighter plan needs too many calls.
        target_chars = max(1, max_input_chars * len(support_units) // remaining)
        try:
            smaller_units = pack(support_diff, max_input_chars=target_chars)
        except ValueError:
            smaller_units = support_units
        if len(smaller_units) <= remaining:
            support_units = smaller_units
    return implementation_units + support_units
