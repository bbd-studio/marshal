from difflib import unified_diff

import pytest

from marshal_core.review_git_zero_flow import git_zero_flows


@pytest.mark.parametrize("filter_zero", [False, True])
def test_zero_trace_preserves_sequence_elements_across_imports_and_fields(filter_zero):
    producer = "app/sizes.py"
    gateway = "app/start.py"
    consumer = "app/reader.py"
    original = "def span(record):\n    return record.capacity\n"
    changed = "def span(record):\n    if record.scratch:\n        return 0\n    return record.capacity\n"
    patch = f"diff --git a/{producer} b/{producer}\n" + "".join(unified_diff(
        original.splitlines(keepends=True), changed.splitlines(keepends=True), f"a/{producer}", f"b/{producer}",
    ))
    sources = {
        producer: changed,
        gateway: (
            "from app.sizes import span\nfrom app.reader import Reader\n"
            "def group_spans(records):\n    return [span(record) for record in records] or [16]\n"
            "def launch(records):\n    sizes = group_spans(records)\n    return Reader(spans=sizes)\n"
        ),
        consumer: (
            "class Reader:\n    def __init__(self, spans):\n        self.spans = list(spans)\n"
            "    def calculate(self, total):\n        return sum(total // size for size in self.spans"
            + (" if size > 0" if filter_zero else "") + ")\n"
        ),
    }

    def read(side, path):
        return (original if side == "base" and path == producer else sources[path]).splitlines(keepends=True)

    candidates, excerpts = git_zero_flows(patch, paths=sources, read=read, head="frozen")
    if filter_zero:
        assert not candidates and not excerpts
        return
    candidate, = candidates
    assert candidate["source"] == {"path": producer, "line": 3, "step": "new return 0"}
    assert candidate["sink"] == {"path": consumer, "line": 5}
    assert {step["path"] for step in candidate["trace"]} == set(sources)
    assert all(piece.revision == "frozen" and piece.paths == [producer] for piece in excerpts)
