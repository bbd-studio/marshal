"""Trace newly added prefix length calls after precomputed PHP match offsets."""

import json
import re

from marshal_core.review_php_traits import masked_php_source


_PREFIX = re.compile(
    r"\s*\$\w+\s*=\s*(?P<counter>\\?grapheme_strlen|[A-Z]\w*::length)"
    r"\(\\?substr\((?P<message>\$\w+),\s*0,\s*(?P<offset>\$\w+)\)\);\s*$"
)
_LOOP = re.compile(r"(?P<indent> *)foreach\s*\(\s*(?P<matches>\$\w+)\[0\]\s+as\s+"
                   r"(?:\$\w+\s*=>\s*)?(?P<item>\$\w+)\s*\)\s*\{\s*$")
_MATCHES = re.compile(r"\s*\\?preg_match_all\([^,]*,\s*(?P<message>\$\w+),\s*"
                      r"(?P<matches>\$\w+),\s*\\?PREG_OFFSET_CAPTURE\);\s*$")


def _sites(source):
    code = masked_php_source(source)
    if "<<<" in code:
        return
    lines = code.splitlines()
    for index, line in enumerate(lines):
        prefix = _PREFIX.fullmatch(line)
        if prefix is None:
            continue
        loop_line = next((i for i in range(index - 1, max(-1, index - 65), -1)
                          if _LOOP.fullmatch(lines[i])), None)
        if loop_line is None:
            continue
        loop = _LOOP.fullmatch(lines[loop_line])
        if any(value.strip() and len(value) - len(value.lstrip()) <= len(loop["indent"])
               for value in lines[loop_line + 1:index + 1]):
            continue
        offset = re.escape(prefix["offset"])
        assignment = re.compile(rf"\s*{offset}\s*(?:[+*/-]?=(?!=)|\+\+|--)")
        position = next((i for i in range(index - 1, loop_line, -1) if assignment.match(lines[i])), None)
        if position is None or not re.fullmatch(
            rf"\s*{offset}\s*=\s*{re.escape(loop['item'])}\[1\];\s*", lines[position],
        ):
            continue
        for matcher in range(loop_line - 1, max(-1, loop_line - 17), -1):
            match = _MATCHES.fullmatch(lines[matcher])
            if (match is not None and match["message"] == prefix["message"]
                    and match["matches"] == loop["matches"]):
                key = prefix["counter"], prefix["message"], prefix["offset"], loop["matches"]
                yield key, {"prefix_line": index + 1, "match_line": matcher + 1,
                            "loop_line": loop_line + 1, "offset_line": position + 1,
                            "counter": prefix["counter"], "message": prefix["message"]}
                break


def php_prefix_observations(locations, read):
    """Show the new recount site together with the precomputed offset source."""
    observations = []
    for file, index in locations.items():
        if not file.endswith(".php"):
            continue
        source = "".join(read("head", file))
        if "PREG_OFFSET_CAPTURE" not in source or "substr" not in source:
            continue
        rows = [(key, row) for key, row in _sites(source) if index.get(row["prefix_line"]) == "changed_line"]
        if not rows:
            continue
        existing = {key for key, _ in _sites("".join(read("base", file)))}
        lines = source.splitlines()
        for key, row in rows:
            if key in existing:
                continue
            observations.append({
                "file": file, **row,
                "match_expression": lines[row["match_line"] - 1].strip(),
                "iteration_expression": lines[row["loop_line"] - 1].strip(),
            })
        if len(observations) >= 3:
            return observations[:3]
    return observations


def php_prefix_guidance(rows):
    return (
        "PHP source evidence. preg_match_all supplies byte-offset matches before the loop. The listed "
        "call counts a prefix ending at a captured offset on each execution. Check whether offsets "
        "grow with input length and whether the counter reads the whole prefix. Distinguish cumulative "
        "work, peak memory and formatted output.\n"
        + json.dumps(rows, separators=(",", ":"))
    )
