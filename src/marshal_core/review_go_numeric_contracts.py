"""Measurements for fixed-precision Go text passed to a decoding callback."""

import json
import re


_FMT_IMPORT = re.compile(r'^\s*(?:import\s+)?"fmt"\s*(?://.*)?$')
_FIXED_FLOAT = re.compile(
    r'^\s*(?P<text>[A-Za-z_]\w*)\s*(?:=|:=)\s*fmt\.Sprintf\("%f",\s*[A-Za-z_]\w*\)\s*(?://.*)?$'
)
_FLOAT_CASE = re.compile(r"^\s*case\s+float64:\s*(?://.*)?$")
_FUNCTION = re.compile(r"^\s*func\s")
_FMT_SHADOW = re.compile(r"\bfmt(?:\s*,\s*\w+)*\s*(?:=|:=)|\bvar\s+fmt\b|\bfmt\s+(?:\*|\w)")

_EXAMPLE = {
    "runtime": "go1.25.1",
    "operations": ["fmt.Sprintf(\"%f\", value)", "strconv.ParseFloat(formatted, 64)"],
    "examples": [
        {"input_decimal": "0.0000000001", "formatted": "0.000000", "reparsed": 0, "unchanged": False},
        {"input_decimal": "1.23456789", "formatted": "1.234568", "reparsed": 1.234568, "unchanged": False},
        {"input_decimal": "1.5", "formatted": "1.500000", "reparsed": 1.5, "unchanged": True},
    ],
}


def go_numeric_observations(locations, read):
    """Identify changed float64 formatting forwarded to UnmarshalText."""
    rows = []
    for path, index in locations.items():
        changed = [line for line, status in index.items() if status == "changed_line"]
        if not path.endswith(".go") or not changed:
            continue
        source = read("head", path)
        if not any(_FMT_IMPORT.fullmatch(line.rstrip()) for line in source[:160]):
            continue
        for number in changed:
            if not 2 <= number <= len(source) or not _FLOAT_CASE.match(source[number - 2]):
                continue
            formatted = _FIXED_FLOAT.fullmatch(source[number - 1].rstrip())
            if formatted is None:
                continue
            earlier = source[max(0, number - 49):number - 1]
            owner = next((i for i, line in enumerate(reversed(earlier), 1) if _FUNCTION.match(line)), None)
            if owner is None or any(_FMT_SHADOW.search(line) for line in earlier[-owner:]):
                continue
            value = re.escape(formatted["text"])
            delivery = re.compile(rf"\.UnmarshalText\(\s*\[\]byte\(\s*{value}\s*\)\s*\)")
            reassigned = re.compile(rf"^\s*{value}\s*(?:=|:=|\+=)")
            for later, line in enumerate(source[number:number + 16], number + 1):
                if _FUNCTION.match(line) or reassigned.match(line):
                    break
                if not line.lstrip().startswith("//") and delivery.search(line):
                    rows.append({"path": path, "line": number, "callback_line": later,
                                 "format": 'fmt.Sprintf("%f", float64)'})
                    break
            if len(rows) == 3:
                return rows
    return rows


def go_numeric_guidance(rows):
    return (
        "Go numeric text measurements from standalone standard-library calls. Consult the actual "
        "public parser's accepted syntax before giving an example. Trace a valid decimal literal "
        "through the changed formatting and callback, and distinguish changed spelling from a "
        "changed numeric value.\n"
        + json.dumps({"locations": rows, **_EXAMPLE}, ensure_ascii=False)
    )
