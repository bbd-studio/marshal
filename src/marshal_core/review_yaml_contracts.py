"""Pinned source triggers for independently measured YAML indentation behavior."""

import json
import re


_HEADER = re.compile(r'\bwriteln!\(\s*(?P<writer>[A-Za-z_][\w.]*)\s*,\s*" \|[-+]?"\s*\)')
_LINES = re.compile(r"\bfor\s+(?P<name>[A-Za-z_]\w*)\s+in\s+\w+\.split\(\s*'\\n'\s*\)")
_FUNCTION = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s")

_YAML_EXAMPLES = {
    "specification": "https://yaml.org/spec/1.2.2/#8111-block-indentation-indicator",
    "parsers": ["PyYAML 6.0.4 SafeLoader", "PyYAML 6.0.4 CSafeLoader"],
    "examples": [
        {"input": "note: |-\n    first\n  second\n", "error": "ParserError"},
        {"input": "note: |2-\n    first\n  second\n", "value": "  first\nsecond"},
        {"input": "note: |-\n    first\n    second\n", "value": "first\nsecond"},
        {"input": "note: |-\n  first \n  second\n", "value": "first \nsecond"},
    ],
}


def yaml_literal_observations(locations, read):
    """Find changed Rust headers that precede a matching multiline writing loop."""
    observations = []
    for path, index in locations.items():
        changed = [line for line, state in index.items() if state == "changed_line"]
        if not path.endswith(".rs") or not changed:
            continue
        source = read("head", path)
        for number in changed:
            if not 1 <= number <= len(source) or source[number - 1].lstrip().startswith("//"):
                continue
            header = _HEADER.search(source[number - 1])
            if not header:
                continue
            nearby = []
            for text in source[number:number + 32]:
                if _FUNCTION.match(text):
                    break
                if not text.lstrip().startswith("//"):
                    nearby.append(text)
            following = "".join(nearby)
            loop = _LINES.search(following)
            if not loop:
                continue
            write = rf'\bwriteln!\(\s*{re.escape(header["writer"])}\s*,\s*"{{}}"\s*,\s*{loop["name"]}\s*\)'
            if re.search(write, following[loop.end():]):
                observations.append({"path": path, "line": number, "header": header[0]})
                if len(observations) == 3:
                    return observations
    return observations


def yaml_literal_guidance(rows):
    return (
        "YAML literal block indentation measurements from standalone parser fixtures. Trace what the "
        "changed writer emits for an accessible multiline input. Compare the first non-empty line's "
        "indentation with later lines and distinguish invalid YAML from a successfully parsed, altered "
        "value. Confirm the public write/read behavior before reporting a failure.\n"
        + json.dumps({"locations": rows, **_YAML_EXAMPLES}, ensure_ascii=False)
    )
