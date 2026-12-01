from hashlib import sha256
import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_patch_units import file_sections, large_patch_units, plan_hunk_review, reserve_hunk_context, review_input
from marshal_core.review_value_fixtures import ValueFixtureSet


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


@pytest.mark.parametrize("separate_support", [False, True])
def test_file_keeps_both_hunks_when_call_budget_allows(separate_support):
    def header(name):
        return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"

    first = header("a.py") + "@@ -1 +1 @@\n-old\n+" + "y" * 20 + "\n"
    middle = header("b.py")
    start = "@@ -1 +1 @@\n-old\n+ruby\n"
    end = "@@ -11 +11 @@\n-old\n+steel\n"
    last = header("c.py") + "@@ -1 +1 @@\n-old\n+" + "z" * 20 + "\n"
    diff = first + middle + start + end + last
    dense = [first + middle + start, middle + end + last]
    limit = len(review_input(dense[1], ""))

    preferred, trimmed = plan_hunk_review(
        diff, limit, 3, context_for_patch=lambda _: "", separate_support_files=separate_support,
    )
    assert preferred == [first, middle + start + end, last]
    assert not trimmed
    compact, trimmed = plan_hunk_review(
        diff, limit, 2, context_for_patch=lambda _: "", separate_support_files=separate_support,
    )
    assert compact == dense
    assert not trimmed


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


def test_grouped_review_keeps_regression_fixture_when_controls_exceed_budget(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True)

    git("init", "-q")
    git("config", "user.name", "Probe")
    git("config", "user.email", "probe@example.invalid")
    source = tmp_path / "parser.py"
    source.write_text("multiplier = 1000\n")
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text("multiplier = 1\n")
    git("commit", "-qam", "head")
    patch = git("diff", "HEAD^", "HEAD")
    limit = len(review_input(patch, "")) + 900

    def measurement(name, expected, base, head):
        return {
            "input": name, "paths": ["parser.py"], "head_line": 1,
            "check": {"id": name, "title": name, "expected": expected,
                      "base": {"status": "observed", "value": base},
                      "head": {"status": "observed", "value": head}},
        }

    long_value = "x" * 1800
    fixtures = ValueFixtureSet(
        patch_sha256=sha256(patch.encode()).hexdigest(),
        base_revision=git("rev-parse", "HEAD^").strip(),
        head_revision=git("rev-parse", "HEAD").strip(),
        definition_sha256="d" * 64,
        fixtures=[measurement("large control", long_value, long_value, long_value),
                  measurement("wrong epoch", 1000, 1000, 1)],
    )

    class Model:
        name = "offline"
        requests = []

        def complete(self, system, user, max_tokens):
            assert len(user) <= limit
            self.requests.append(json.loads(user))
            return '{"findings":[]}', {}

    model = Model()
    report = review_git(tmp_path, "HEAD^", "HEAD", model, max_calls=1, max_input_chars=limit,
                        split_large_patch=True, value_fixtures=fixtures)
    request, = model.requests
    assert request["patch"] == patch
    assert '"input": "wrong epoch"' in request["related_source"]
    assert '"input": "large control"' not in request["related_source"]
    unit, = report["observations"]["units"]
    assert unit["check_ids"] == ["wrong epoch"]
    assert unit["omitted_count"] == 1 and unit["omitted_check_ids"] == ["large control"]
    assert report["checks"]["regressions"] == ["wrong epoch"]
    assert [row["check_id"] for row in report["verified_controls"]] == ["large control"]
