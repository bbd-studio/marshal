from hashlib import sha256
import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_git_tuple_ordering import changed_tuple_sorts
from marshal_core.review_patch_locations import patch_deletion_anchors, patch_locations
from marshal_core.review_patch_units import file_sections, review_input


SOURCE = """def listing(items):
    rows = []
    for value in items:
        rows.append((value.name, value))
    rows.sort()
    return rows
"""


@pytest.mark.parametrize("source", (
    SOURCE.replace("rows.sort()", "rows.sort(key=lambda row: row[0])"),
    SOURCE.replace("rows.sort()", "other.sort()"),
    SOURCE.replace("rows.sort()", "rows = []\n    rows.sort()"),
    SOURCE.replace("rows.sort()", "else:\n        rows = []\n    rows.sort()"),
))
def test_sort_observation_requires_unkeyed_ordering_of_the_same_rows(source):
    locations = {"catalog.py": {3: "changed_line", 5: "changed_line"}}
    assert changed_tuple_sorts(locations, lambda side, path: source.splitlines(keepends=True)) == []


@pytest.mark.parametrize("mixed", (False, True))
def test_review_git_can_forward_removed_sort_guards(tmp_path, mixed):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = tmp_path / "catalog.py"
    far_away = "\n" * 16 + "def unrelated():\n    return 1\n"
    source.write_text(
        SOURCE.replace("        rows.append", "        if value.hidden:\n            continue\n        rows.append")
        + far_away
    )
    git("add", "catalog.py")
    git("commit", "-qm", "base")
    source.write_text(SOURCE + (far_away.replace("return 1", "return 2") if mixed else far_away))
    git("commit", "-qam", "head")
    patch = git("diff", "HEAD^", "HEAD")
    assert "+    rows.sort()" not in patch
    zero_context = git("diff", "-U0", "HEAD^", "HEAD")
    assert 4 in patch_deletion_anchors(zero_context)["catalog.py"]
    rows = changed_tuple_sorts(
        patch_locations(zero_context), lambda side, path: source.read_text().splitlines(keepends=True),
        deletion_anchors=patch_deletion_anchors(zero_context),
    )
    assert [row["line"] for row in rows] == [5]

    class Model:
        name = "offline"

        def __init__(self):
            self.requests = []

        def complete(self, system, user, max_tokens):
            self.requests.append(json.loads(user))
            return '{"findings":[]}', {}

    model = Model()
    report = review_git(tmp_path, "HEAD^", "HEAD", model, max_calls=1, check_stdlib_call_context=True)
    row, = report["investigation"]["tuple_ordering_observations"]
    assert row == {
        "path": "catalog.py", "line": 5, "operation": "rows.sort()",
        "leading_fields": ["value.name"], "final_field": "value",
    }
    assert len(model.requests) == 1 and model.requests[0]["patch"] == patch
    assert 'tie on all leading fields' in model.requests[0]["related_source"]

    for limits in ({}, {"check_stdlib_call_context": True, "max_input_chars": len(review_input(patch, "")) + 200}):
        model = Model()
        report = review_git(tmp_path, "HEAD^", "HEAD", model, max_calls=1, **limits)
        assert "tuple_ordering_observations" not in report["investigation"]
        assert "Pinned Python tuple ordering observations" not in model.requests[0].get("related_source", "")


def test_grouped_sort_context_uses_the_matching_hunk_and_remaining_budget(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = tmp_path / "catalog.py"
    source.write_text(SOURCE.replace("        rows.append", "        if value.hidden:\n            continue\n        rows.append"))
    docs = tmp_path / "docs"
    docs.mkdir()
    notes = [docs / f"note_{number}.md" for number in range(2)]
    for note in notes:
        note.write_text("short example\n")
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text(SOURCE)
    for note in notes:
        note.write_text("x" * 450 + "\n")
    git("commit", "-qam", "head")
    patch = git("diff", "HEAD^", "HEAD")
    sections = sorted(file_sections(patch))
    tight = max(len(review_input(section, "")) for section in sections)

    class Model:
        name = "offline"

        def __init__(self):
            self.requests = []

        def complete(self, system, user, max_tokens):
            self.requests.append(user)
            return '{"findings":[]}', {}

    for limit, expect_observation in ((tight + 240, True), (tight, False)):
        model = Model()
        report = review_git(tmp_path, "HEAD^", "HEAD", model, max_calls=4,
                            max_input_chars=limit, split_large_patch=True, check_stdlib_call_context=True)
        assert report["status"] == "complete"
        assert report["investigation"]["mode"] == "full_patch_hunk_groups"
        assert all(len(request) <= limit for request in model.requests)
        payloads = [json.loads(request) for request in model.requests]
        assert sorted(section for payload in payloads for section in file_sections(payload["patch"])) == sections
        related = [payload for payload in payloads if "Pinned Python tuple ordering" in payload["related_source"]]
        assert bool(related) == expect_observation
        assert all("a/catalog.py" in payload["patch"] and "a/docs/" not in payload["patch"] for payload in related)
        assert bool(report["tuple_ordering_units"]) == expect_observation
        if expect_observation:
            metadata, = report["tuple_ordering_units"]
            payload, = related
            assert metadata["context_sha256"] == sha256(payload["related_source"].encode()).hexdigest()
            assert report["units"][metadata["unit"] - 1] == sha256(payload["patch"].encode()).hexdigest()
