"""Small source helpers for lexical JavaScript and TypeScript checks."""

import re


_IGNORED = re.compile(r'`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*.*?\*/', re.DOTALL)


def mask_noncode(source):
    return _IGNORED.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), source)


def brace_body(source, start):
    """Return the body after an opening brace in a masked source string."""
    depth = 1
    for match in re.finditer(r"[{}]", source[start:]):
        depth += 1 if match[0] == "{" else -1
        if depth == 0:
            return source[start:start + match.start()]
    return ""


def source_line(source, offset):
    return source.count("\n", 0, offset) + 1
