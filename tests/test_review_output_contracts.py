from difflib import unified_diff

from marshal_core.review_output_contracts import OutputWriteSpec, discover_output_writes


def test_output_check_traces_a_new_write_and_respects_copies_and_guards():
    before = "import provider as pd\nfrom numeric import mod\n\ndef partition(key):\n    return key\n"
    setup = "    value = pd.hashes(key).values\n    buffer = value\n"
    writer = "    mod(value, 5, out=buffer)\n"
    spec = OutputWriteSpec.model_validate({"contracts": [{
        "producer": "provider.hashes", "attribute": "values", "writers": ["numeric.mod"],
        "repository": "org/provider", "revision": "provider-commit", "environment": "provider 3",
        "sources": [{"path": "buffers.py", "start_line": 1, "end_line": 1}],
    }]})
    prefix = before.removesuffix("    return key\n")

    def scan(after):
        trees = {"base": {"run.py": before}, "head": {"run.py": after},
                 "provider-commit": {"buffers.py": "result.flags.writeable = False\n"}}
        diff = "diff --git a/run.py b/run.py\n" + "".join(unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True), "a/run.py", "b/run.py",
        ))
        return discover_output_writes(
            diff, "org/app", "base", "head", spec,
            tracked=lambda repo, revision: trees[revision],
            read=lambda repo, revision, path: trees[revision][path],
            resolve=lambda repo, revision: revision,
        )

    rows, sources = scan(prefix + setup + writer)
    row, = rows
    assert (row.producer, row.attribute, row.writer) == ("provider.hashes", "values", "numeric.mod")
    assert (row.anchor_path, row.producer_line, row.line) == ("run.py", 5, 7)
    assert {source.revision for source in sources} == {"head", "provider-commit"}
    assert scan(prefix + setup + "    buffer = buffer.copy()\n" + writer) == ([], [])
    assert scan(prefix + setup + "    if value.flags.writeable:\n    " + writer) == ([], [])
    unguarded, _ = scan(prefix + setup + "    if value.flags.writeable:\n        pass\n" + writer)
    assert len(unguarded) == 1
    assert scan(prefix + setup + "    if key:\n        buffer = buffer.copy()\n" + writer) == ([], [])
    assert scan(prefix + setup + "    mod(value, 5)\n") == ([], [])
