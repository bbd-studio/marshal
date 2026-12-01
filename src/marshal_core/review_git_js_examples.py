"""Measure a small subset of JavaScript report examples from their literal values."""

import ast
from math import floor, isfinite
import operator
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
_NUMERIC_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_NUMERIC_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_NUMERIC_EXPRESSION = re.compile(r"(?:Math\.floor|[\t ()+*/.=0-9eE-])+\Z")
_DECIMAL_LITERAL = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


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


def _number(node):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        value = float(node.value)
    elif isinstance(node, ast.BinOp) and (apply := _NUMERIC_BINARY.get(type(node.op))):
        value = apply(_number(node.left), _number(node.right))
    elif isinstance(node, ast.UnaryOp) and (apply := _NUMERIC_UNARY.get(type(node.op))):
        value = apply(_number(node.operand))
    elif (isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords
          and isinstance(node.func, ast.Attribute) and node.func.attr == "floor"
          and isinstance(node.func.value, ast.Name) and node.func.value.id == "Math"):
        argument = _number(node.args[0])
        value = argument if argument == 0.0 else float(floor(argument))
    else:
        raise ValueError("expression is not a supported numeric literal operation")
    if not isfinite(value):
        raise ValueError("nonfinite numeric literal operation")
    return value


def _measure_number(example):
    if "++" in example or "--" in example or not _NUMERIC_EXPRESSION.fullmatch(example) or any(
        token[0].startswith("0") and len(token[0]) > 1 and token[0][1].isdigit()
        for token in _DECIMAL_LITERAL.finditer(example)
    ):
        return None
    terms = example.split("===")
    if len(terms) not in (1, 2):
        return None
    trees = [ast.parse(term.strip(), mode="eval").body for term in terms]
    if not any(isinstance(node, (ast.Call, ast.BinOp)) for tree in trees for node in ast.walk(tree)):
        return None
    values = [_number(tree) for tree in trees]
    result = {"output": values[0]}
    if len(values) == 2:
        result.update(expected=values[1], equal=values[0] == values[1])
    return result


def observe_js_numeric_examples(findings):
    """Evaluate closed finite arithmetic without loading the reviewed JavaScript."""
    seen = set()
    observations = []
    for finding in findings[:8]:
        if PurePosixPath(finding["file"]).suffix not in _JS_FILES:
            continue
        for field in ("trigger", "effect", "evidence"):
            for fragment in _CODE.findall(finding.get(field, "")[:4000]):
                expression = fragment.strip()
                identity = finding["key"], expression
                if identity in seen:
                    continue
                seen.add(identity)
                try:
                    measured = _measure_number(expression)
                except (ArithmeticError, SyntaxError, ValueError, RecursionError):
                    continue
                if measured is not None:
                    observations.append({"finding": finding["key"], "example": expression, **measured})
                    if len(observations) == 8:
                        return observations
    return observations
