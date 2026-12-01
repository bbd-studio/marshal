"""Compare changed JS string selectors against existing declared categories."""

import json
from pathlib import PurePosixPath
import re

from marshal_core.review_js_dependencies import _text, _tree

_JS_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"}
_ID_FIELDS = ("name", "id", "key")
_CATEGORY_FIELDS = ("group", "groups", "kind", "category", "categories", "type", "tags")
_METHODS = {"startsWith", "endsWith"}


def _walk(root):
    pending = [root]
    while pending:
        item = pending.pop()
        yield item
        pending.extend(reversed(item.named_children))


def _parse(path, source):
    try:
        return _tree(path.removesuffix(".cts") + ".ts" if path.endswith(".cts") else path, source)
    except (UnicodeDecodeError, ValueError):
        return None


def _string(node):
    if node is None or node.type != "string":
        return ""
    value = _text(node)[1:-1]
    return value if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,47}", value) else ""


def _classified_objects(root, label):
    for obj in _walk(root):
        if obj.type != "object":
            continue
        props = {_text(pair.child_by_field_name("key")).strip("'\""): pair.child_by_field_name("value")
                 for pair in obj.named_children if pair.type == "pair"}
        field = next((key for key in _ID_FIELDS if _string(props.get(key))), None)
        if field is None:
            continue
        for category in _CATEGORY_FIELDS:
            node = props.get(category)
            if node is None:
                continue
            candidates = node.named_children if node.type == "array" else (node,)
            if any(_string(value) == label for value in candidates):
                yield obj.start_point.row + 1, field, _string(props[field]), category


def js_selector_observations(locations, read, lookup):
    """Return small source leads. Resolve dispatch, exceptions and semantic intent during review."""
    observations = []
    labels = {}
    for path, changed in locations.items():
        if PurePosixPath(path).suffix not in _JS_SUFFIXES or "test" in PurePosixPath(path).parts:
            continue
        root = _parse(path, "".join(read("head", path)))
        if root is None:
            continue
        for call in _walk(root):
            line = call.start_point.row + 1
            if call.type != "call_expression" or line not in changed:
                continue
            function = call.child_by_field_name("function")
            args = call.child_by_field_name("arguments")
            if function is None or args is None or len(args.named_children) != 1:
                continue
            method = _text(function.child_by_field_name("property"))
            label = _string(args.named_children[0])
            if method not in _METHODS or not label or len(label) < 3:
                continue
            prior_scopes = labels.get(label)
            if prior_scopes is None:
                if len(labels) >= 4:
                    continue
                prior_scopes = []
                for candidate in lookup(label):
                    content = read("base", candidate)
                    if not content:
                        continue
                    source_lines = list(content)
                    base = _parse(candidate, "".join(source_lines))
                    if base is None:
                        continue
                    for item_line, id_field, name, category in _classified_objects(base, label):
                        prior_scopes.append({
                            "path": candidate, "line": item_line, "id_field": id_field, "id": name,
                            "category_field": category,
                            "source": "".join(source_lines[max(0, item_line-1):item_line+9])[:800],
                        })
                    if len(prior_scopes) >= 12:
                        break
                labels[label] = prior_scopes
            matches = [row for row in prior_scopes
                       if not (row["id"].lower().startswith(label.lower()) if method == "startsWith"
                               else row["id"].lower().endswith(label.lower()))]
            if matches:
                observations.append({"path": path, "line": line, "changed_selector": _text(call),
                                     "category": label, "existing_examples": matches[:3]})
                if len(observations) >= 4:
                    return observations
    return observations


def git_js_selector_observations(locations, read, base, git):
    def lookup(label):
        expression = rf"(^|[^[:alnum:]_])({'|'.join(_CATEGORY_FIELDS)})[[:space:]]*:[[:space:]]*\[?[[:space:]]*['\"]{re.escape(label)}['\"]"
        raw = git("-c", "grep.threads=1", "grep", "-l", "-z", "-I", "-E", "-e", expression, base, "--",
                  *(f"*{suffix}" for suffix in sorted(_JS_SUFFIXES)), allow_no_match=True)
        candidates = [path.removeprefix(base + ":") for path in raw.split("\0") if path and not re.search(
            r"(^|[/._-])(fixtures?|tests?|specs?|templates?|examples?|__tests__)([/._-]|$)", path,
        )]
        return sorted(candidates, key=lambda path: (label.casefold() in PurePosixPath(path).name.casefold(), path))[:40]

    return js_selector_observations(locations, read, lookup)


def render_js_selector_observations(rows):
    return (
        "A changed string predicate matches only a prefix or suffix, and existing base declarations use "
        "the same literal as a category. These declarations are potential examples only. Verify that "
        "the changed predicate actually classifies those records and that a fallback does not cover them. "
        "Identify what real application behavior changes for the example before reporting.\n"
        + json.dumps(rows, ensure_ascii=False)
    ) if rows else ""
