import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_patch_units import file_sections, large_patch_units, reserve_hunk_context, review_input


def test_oversized_review_covers_every_hunk_under_the_call_limit(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    git("init", "-q")
    git("config", "user.name", "Probe")
    git("config", "user.email", "probe@example.invalid")
    (tmp_path / "docs").mkdir()
    paths = (tmp_path / "docs" / "file0.md", tmp_path / "file1.py")
    for n, path in enumerate(paths):
        path.write_text(f"value = {n}\n")
    git("add", ".")
    git("commit", "-qm", "base")
    for n, path in enumerate(paths):
        path.write_text(f"value = '{'x' * 90}{n}'\n")
    git("commit", "-qam", "head")

    class Model:
        name = "offline"
        diffs = []

        def complete(self, system, user, max_tokens):
            self.diffs.append(json.loads(user)["patch"])
            assert len(user) <= 290
            return '{"findings":[]}', {}

    plain = Model()
    with pytest.raises(ValueError, match="within the configured character limit"):
        review_git(tmp_path, "HEAD^", "HEAD", plain, max_input_chars=290, max_calls=2)
    assert plain.diffs == []
    result = review_git(tmp_path, "HEAD^", "HEAD", plain, max_input_chars=290,
                        max_calls=2, split_large_patch=True)
    assert result["status"] == "complete"
    assert result["investigation"]["mode"] == "full_patch_hunk_groups"
    assert result["investigation"]["groups_completed"] == 2
    assert len(result["units"]) == len(plain.diffs) == 2
    assert {name for diff in plain.diffs for name in ("docs/file0.md", "file1.py") if name in diff} == {
        "docs/file0.md", "file1.py",
    }


def test_support_file_partition_can_yield_to_the_total_call_limit():
    def section(path):
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"

    main, docs = section("main.py"), section("docs/user guide.md")
    diff = docs + main
    limit = len(review_input(diff, ""))
    separated = large_patch_units(diff, limit, 2)
    assert separated == [main, docs]
    assert sorted(section for unit in separated for section in file_sections(unit)) == sorted(file_sections(diff))
    assert large_patch_units(diff, limit, 1) == [diff]

    go_tests = section("go/client_test.go")
    go_diff = go_tests + main
    go_limit = len(review_input(go_diff, ""))
    assert large_patch_units(go_diff, go_limit, 2) == [main, go_tests]


def test_reserve_hunk_context_splits_only_when_complete_hunks_and_call_budget_allow():
    header = "diff --git a/main.py b/main.py\n--- a/main.py\n+++ b/main.py\n"
    first = "@@ -1 +1 @@\n-old\n+has_evidence\n"
    second = "@@ -9 +9 @@\n-old\n+" + "x" * 120 + "\n"
    incoming = header + first + second
    limit = len(review_input(incoming, ""))

    def context(patch):
        return "recorded " * 10 if "+has_evidence" in patch else ""

    assert reserve_hunk_context([incoming], limit, 2, context) == [header + first, header + second]
    assert reserve_hunk_context([incoming], limit, 1, context) == [incoming]
    shorter_limit = len(review_input(header + first, context(first))) - 1
    assert reserve_hunk_context([incoming], shorter_limit, 2, context) == [incoming]
