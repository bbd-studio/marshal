"""Route independently measured CSS behavior to matching ordinary layout reviews."""

from pathlib import PurePosixPath
import re

from marshal_core.review_patch_locations import patch_file_paths
from marshal_core.review_patch_units import file_sections


_STYLE_SUFFIXES = {".css", ".scss", ".sass", ".less", ".js", ".jsx", ".ts", ".tsx"}
_FIT_CONTENT = re.compile(r"""^\+[ \t]*width[ \t]*:[ \t]*["']?fit-content["']?(?=[ \t]*[,;}\r\n]|$)""", re.M)
_DESCENDANT = re.compile(
    r"""^-[ \t]*["']&(?P<suffix>-[\w-]+)["'][ \t]*:[ \t]*\{[ \t]*\r?\n"""
    r"""\+[ \t]*\[`\$\{[\w.$]+\}(?P=suffix)`\][ \t]*:[ \t]*\{""", re.M,
)

CSS_CONTRACT_OBSERVATIONS = {
    "intrinsic_width_wrap": (
        "Independent Chromium 151 fixture. A 120 px container contains a list with a 48-character unbroken token. "
        "With width auto and inherited overflow-wrap: break-word the list is 120 px wide and wraps to four lines. "
        "With width fit-content and the same wrap rule the list is 462.375 px wide on one line. "
        "Changing the wrap rule to anywhere gives 120 px and four lines again. Confirm the actual container, "
        "width constraints and inherited wrapping in the reviewed code."
    ),
    "nested_selector_match": (
        "Independent Chromium 151 fixture. One zero-width element has both panel and is-empty classes, "
        "with a child content wrapper and a wider marker. The selector .panel.is-empty > .content gives the "
        "wrapper overflow hidden and the marker cannot be hit. The selector .panel .is-empty > .content "
        "leaves overflow visible and the marker can be hit. Confirm how the project's nesting syntax emits "
        "selectors and which element carries the classes."
    ),
}


def css_contracts(diff: str) -> list[str]:
    if not diff.startswith("diff --git "):
        return []
    observed = set()
    for section in file_sections(diff):
        if not any(PurePosixPath(path).suffix.lower() in _STYLE_SUFFIXES for path in patch_file_paths(section)):
            continue
        if _FIT_CONTENT.search(section):
            observed.add("intrinsic_width_wrap")
        if _DESCENDANT.search(section):
            observed.add("nested_selector_match")
    return sorted(observed)
