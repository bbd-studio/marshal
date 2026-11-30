"""Select verified native API observations for changed C source regions."""

import re


_DESCRIPTOR_SLOT = re.compile(r"\btp_descr_get\b")
_PY_NONE = re.compile(r"\bPy_None\b")
_SUPPORTED = (".c", ".h", ".cc", ".cpp")
# Measured by the fixed native probe in the evaluation suite. These samples
# characterize str.upper and must not be extrapolated to all descriptors.
_DESCRIPTOR_EXAMPLE = {
    "api": "CPython tp_descr_get",
    "interpreters": ["CPython 3.10.22", "CPython 3.12.3"],
    "example": "str.upper bound through the str class",
    "observations": [
        {"call": "str.upper.__get__(None, str)", "outcome": "returns the original descriptor"},
        {"call": "Direct native slot, object argument NULL", "outcome": "returns the original descriptor"},
        {"call": "Direct native slot, object argument Py_None", "outcome": "raises TypeError"},
    ],
}


def native_contract_observations(locations, read):
    """Only attach a probe when a changed hunk touches the relevant API or operand."""
    rows = []
    for path, indexes in locations.items():
        if not path.endswith(_SUPPORTED):
            continue
        source = read("head", path)
        shown = set()
        for number, state in indexes.items():
            if state != "changed_line" or not 1 <= number <= len(source):
                continue
            changed = source[number - 1]
            if not (_PY_NONE.search(changed) or _DESCRIPTOR_SLOT.search(changed)):
                continue
            neighbors = source[max(0, number - 13):number + 12]
            if not any(_PY_NONE.search(line) for line in neighbors):
                continue
            location = next((start for start, line in enumerate(neighbors, max(1, number - 12))
                             if _DESCRIPTOR_SLOT.search(line)), None)
            if location is None or location in shown:
                continue
            shown.add(location)
            rows.append({"file": path, "line": location, **_DESCRIPTOR_EXAMPLE})
            if len(rows) == 2:
                return rows
    return rows
