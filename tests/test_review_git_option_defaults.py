from difflib import unified_diff

import pytest

from marshal_core.review_git_option_defaults import git_option_defaults


@pytest.mark.parametrize("peer_changed", [False, True])
def test_omitted_flags_are_compared_with_an_unchanged_consumer(peer_changed):
    producer = "encode/mode.py"
    consumer = "decode/mode.py"
    source = (
        "def render(**options):\n"
        "    enabled = options.get('analysis', False) or options.get('enable_analysis', False)\n"
        "    return enabled\n"
    )
    after = source.replace("    return", (
        "    if 'analysis' not in options and 'enable_analysis' not in options:\n"
        "        enabled = True\n"
        "    return"
    ))
    reader = (
        "class Decoder:\n"
        "    def __init__(self, **options):\n"
        "        flags = options.pop('render_options', None) or {}\n"
        "        enabled = bool(flags.get('analysis') or flags.get('enable_analysis'))\n"
        "        self.mode = enabled\n"
    )
    corrected = reader.replace("        self.mode", (
        "        if 'analysis' not in flags and 'enable_analysis' not in flags:\n"
        "            enabled = True\n"
        "        self.mode"
    ))

    def diff(path, old, new):
        return f"diff --git a/{path} b/{path}\n" + "".join(unified_diff(
            old.splitlines(keepends=True), new.splitlines(keepends=True), f"a/{path}", f"b/{path}",
        ))

    snapshots = {"base": {producer: source, consumer: reader},
                 "head": {producer: after, consumer: corrected if peer_changed else reader}}
    patch = diff(producer, source, after)
    if peer_changed:
        patch += diff(consumer, reader, corrected)
    rows, excerpts = git_option_defaults(
        patch, paths=snapshots["head"], read=lambda side, path: snapshots[side][path].splitlines(keepends=True),
        base="base-id", head="head-id",
    )
    if peer_changed:
        assert not rows and not excerpts
        return
    row, = rows
    assert row["keys"] == ["analysis", "enable_analysis"]
    assert row["previous_default"] is False and row["new_default"] is True
    assert row["changed"]["path"] == producer and row["unchanged"]["path"] == consumer
    assert {(source.path, source.revision) for source in excerpts} == {
        (producer, "base-id"), (producer, "head-id"), (consumer, "head-id"),
    }
