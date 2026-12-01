"""Collect HTTP response lifecycle facts for changed server-side JavaScript."""

import json
import re

from marshal_core.review_js_dependencies import MAX_JS_SOURCE_BYTES, _literal, _text, _tree
from marshal_core.review_package_constructor import _descendants

_HTTP_MODULES = {"http", "https", "node:http", "node:https", "express"}
_HEADER_PROPERTIES = {"headersSent", "writableEnded", "writableFinished", "closeAllConnections"}
_COMMONJS = re.compile(r"""\brequire\(\s*['"](?:node:)?(?:http|https|express)['"]\s*\)""")


def node_http_observations(locations, lines):
    rows = []
    for path, index in locations.items():
        if not path.endswith((".js", ".mjs", ".cjs", ".ts")):
            continue
        text = "".join(lines("head", path))
        if len(text.encode()) > MAX_JS_SOURCE_BYTES or not any(prop in text for prop in _HEADER_PROPERTIES):
            continue
        try:
            tree = _tree(path, text)
            imports = {_literal(node.child_by_field_name("source")) for node in tree.named_children
                       if node.type == "import_statement"}
        except ValueError:
            continue
        if not imports.intersection(_HTTP_MODULES) and not _COMMONJS.search(text):
            continue
        for node in _descendants(tree):
            if node.type != "member_expression":
                continue
            member = node.child_by_field_name("property")
            if member is None:
                continue
            prop = _text(member)
            line = member.start_point.row + 1
            if prop in _HEADER_PROPERTIES and index.get(line) == "changed_line":
                rows.append({"file": path, "line": line, "property": prop})
                if len(rows) == 8:
                    return rows
    return rows


def node_http_guidance(rows):
    return (
        "Node HTTP lifecycle contract at changed locations. headersSent only tells whether "
        "headers were sent; response body bytes may still be streaming. writableEnded indicates "
        "that end was called, and writableFinished means the output was flushed to the underlying "
        "system. closeAllConnections also closes active HTTP connections. Check actual "
        "receiver type and trace consumers of the predicate through any wait or connection "
        "close. A guard on setting headers can legitimately use headersSent. A completion "
        "claim needs evidence about the body and the actual shutdown caller.\n"
        + json.dumps(rows, ensure_ascii=False)
    )
