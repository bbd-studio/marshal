"""Locate same-line Markdown composition that can change closing-fence parsing."""

import json
import re


_NAME = r"[A-Za-z_$][A-Za-z0-9_$]*"
_COMPOSER = re.compile(
    rf"^\s*const\s+(?P<target>{_NAME})\s*=\s*{_NAME}\s*\?\s*"
    rf"`\$\{{(?P<body>{_NAME})\}}[ \t]+(?P<directive>:[A-Za-z][\w-]*\[(?:\$\{{{_NAME}\}})?\])`"
    r"\s*:\s*(?P=body)\s*;?\s*(?://[^\n]*)?$"
)
_MARKDOWN = re.compile(
    rf"<(?P<component>(?:{_NAME}\.)*(?:{_NAME})?Markdown)\b(?P<properties>[^>]{{0,1000}})>"
)
_EXAMPLES = {
    "parser": "react-markdown 10.1.0",
    "examples": [
        {"input": "```python\nprint(1)\n``` marker",
         "html": '<pre><code class="language-python">print(1)\n``` marker\n</code></pre>'},
        {"input": "```python\nprint(1)\n```\n marker",
         "html": '<pre><code class="language-python">print(1)\n</code></pre>\n<p>marker</p>'},
    ],
}
_LABEL_EXAMPLES = {
    "parser": "react-markdown 10.1.0 / remark-directive 4.0.0",
    "renderer": "standalone tooltip adapter that accepts string children only",
    "samples": [
        {"source": "Ordinary caption :help[Use [brackets]]", "tooltip_values": ["Use [brackets]"]},
        {"source": "Ordinary caption :help[Use ] here]", "tooltip_values": ["Use "]},
        {"source": "Text :help[Use **bold** here]", "tooltip_values": [""]},
    ],
}


def markdown_fence_observations(locations, read):
    """Identify changed literal append operations feeding a nearby Markdown source prop."""
    observations = []
    for path, index in locations.items():
        changed = [line for line, status in index.items() if status == "changed_line"]
        if not path.endswith((".jsx", ".tsx")) or not changed:
            continue
        source = read("head", path)
        for number in changed:
            if not 1 <= number <= len(source):
                continue
            composer = _COMPOSER.fullmatch(source[number - 1].rstrip())
            if not composer:
                continue
            prop = re.compile(r"\bsource\s*=\s*\{\s*" + re.escape(composer["target"]) + r"\s*\}")
            for component in _MARKDOWN.finditer("".join(source[number:number + 14])):
                if prop.search(component["properties"]):
                    observations.append({
                        "path": path, "line": number, "consumer": component["component"],
                        "same_line_directive": composer["directive"],
                    })
                    break
            if len(observations) == 3:
                return observations
    return observations


def markdown_fence_guidance(rows):
    return (
        "Markdown fence measurements from standalone parser fixtures. Trace the exact text appended "
        "by the changed writer and confirm whether the closing fence is still valid. Compare bodies "
        "with and without a final newline and establish which output node receives the marker.\n"
        + json.dumps({"locations": rows, **_EXAMPLES}, ensure_ascii=False)
    )


def markdown_label_locations(rows):
    """Select directives whose labels contain interpolated text."""
    return [row for row in rows if "${" in row["same_line_directive"]]


def markdown_label_guidance(rows):
    return (
        "Markdown text-directive label measurements. Check the exact example against the parser "
        "and verify whether the changed branch supplies the label, a separate tooltip prop, "
        "or both. Distinguish balanced brackets, unmatched closing brackets, and formatted children.\n"
        + json.dumps({"locations": rows, **_LABEL_EXAMPLES}, ensure_ascii=False)
    )
