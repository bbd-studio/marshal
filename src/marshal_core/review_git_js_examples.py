"""Measure a small subset of JavaScript report examples from their literal values."""

from pathlib import PurePosixPath
import re

from marshal_core.review_git_finding_examples import _CODE

_JS_FILES = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
_STRING = r"""(?:"[^"\\\r\n]{0,160}"|'[^'\\\r\n]{0,160}')"""
_NAME = r"[A-Za-z_$][A-Za-z0-9_$]*"
_DIRECT = re.compile(rf"(?P<value>{_STRING})\s*\.split\(\s*(?P<separator>{_STRING})\s*\)")
_CALLBACK = re.compile(
    rf"""(?<![\w$.'"\\]){_NAME}(?:\.{_NAME})*\(\)\.default\(\s*(?P<value>{_STRING})\s*\)"""
    rf"\.transform\(\s*(?:\(\s*(?P<wrapped>{_NAME})\s*\)|(?P<bare>{_NAME}))\s*=>\s*"
    rf"(?P<receiver>{_NAME})\.split\(\s*(?P<separator>{_STRING})\s*\)\s*\)"
    r"(?:\.optional\(\))?",
)


def _examples(text):
    for fragment in _CODE.findall(text):
        if match := _DIRECT.fullmatch(fragment.strip()):
            yield "literal_operation", match
    for match in _CALLBACK.finditer(text):
        if match["receiver"] == (match["wrapped"] or match["bare"]):
            yield "callback_with_literal_input", match


def observe_js_examples(findings):
    """Return only ASCII string operations with explicit literal inputs."""
    results = []
    seen = set()
    for finding in findings[:8]:
        if PurePosixPath(finding["file"]).suffix not in _JS_FILES:
            continue
        for field in ("trigger", "effect"):
            for scope, match in _examples(finding.get(field, "")[:4000]):
                value, separator = match["value"][1:-1], match["separator"][1:-1]
                if not all(item.isascii() and item.isprintable() for item in (value, separator)):
                    continue
                identity = finding["key"], scope, value, separator
                if identity in seen:
                    continue
                seen.add(identity)
                results.append({
                    "finding": finding["key"], "example": match[0], "scope": scope,
                    "operation": "String.prototype.split", "input": value, "separator": separator,
                    "output": value.split(separator) if separator else list(value),
                })
                if len(results) == 8:
                    return results
    return results
