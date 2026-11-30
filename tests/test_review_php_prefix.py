from textwrap import dedent

from marshal_core.review_php_prefix import php_prefix_observations


def test_php_prefix_evidence_follows_captured_offsets_and_excludes_existing_work():
    code = dedent("""\
        <?php
        function columns($message) {
            preg_match_all('/[|]/', $message, $matches, PREG_OFFSET_CAPTURE);
            foreach ($matches[0] as $match) {
                $pos = $match[1];
                $column = grapheme_strlen(substr($message, 0, $pos));
            }
        }
    """)
    locations = {"format.php": {6: "changed_line", 7: "changed_line"}}

    def evidence(head, base=""):
        return php_prefix_observations(
            locations, lambda side, _: (head if side == "head" else base).splitlines(keepends=True),
        )

    assert evidence(code) == [{
        "file": "format.php", "prefix_line": 6, "match_line": 3, "loop_line": 4,
        "offset_line": 5, "counter": "grapheme_strlen", "message": "$message",
        "match_expression": "preg_match_all('/[|]/', $message, $matches, PREG_OFFSET_CAPTURE);",
        "iteration_expression": "foreach ($matches[0] as $match) {",
    }]
    assert evidence(code, code) == []
    clipped = code.replace("        $column", "        $pos = min($pos, 10);\n        $column")
    assert evidence(clipped) == []
