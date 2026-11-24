"""Build review inputs from complete Git file sections and hunks."""

import json
import re


def review_input(patch: str, context: str) -> str:
    return json.dumps({"patch": patch, "related_source": context}, ensure_ascii=False)


def file_sections(diff: str) -> list[str]:
    if not diff.startswith("diff --git "):
        raise ValueError("file and hunk scopes require a Git diff beginning with a file header")
    return [section for section in re.split(r"(?m)(?=^diff --git )", diff) if section]


def hunk_units(diff: str, context: str, max_input_chars: int) -> list[str]:
    """Pack whole hunks in order, retaining their file headers and line coordinates."""
    units = []
    current = ""
    for section in file_sections(diff):
        header, *hunks = re.split(r"(?m)(?=^@@ -\d+)", section)
        if not hunks:
            header, hunks = "", [section]
        include_header = True
        for hunk in hunks:
            addition = (header if include_header else "") + hunk
            if len(review_input(current + addition, context)) > max_input_chars:
                if current:
                    units.append(current)
                current = header + hunk
                if len(review_input(current, context)) > max_input_chars:
                    raise ValueError("a single hunk or file section exceeds the configured character limit")
            else:
                current += addition
            include_header = False
    if current:
        units.append(current)
    return units
