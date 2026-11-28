import json
import subprocess

import marshal_core.review_git as git_review
from marshal_core.review_git import review_git
from marshal_core.review_patch_units import review_input


def test_review_git_discovers_an_unchanged_caller_from_the_pinned_tree(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    caller = tmp_path / "caller.py"
    caller.write_text("from api import compute\nprint(compute(3))\nprint('unchanged result path')\n"
                      + "\n" * 30 + "# Unchanged caller source\n" * 12_000)
    provider = tmp_path / "api.py"
    provider.write_text("def compute(value):\n    return value\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    provider.write_text("def compute(value):\n    return value + 1\n")
    git("commit", "-qam", "head")
    caller.write_text("uncommitted replacement\n")
    original_git = git_review._git

    def handle_git(checkout, *args, **kwargs):
        if "grep" in args and "missing-symbol" in args:
            raise ValueError("pinned Git source objects are missing")
        return original_git(checkout, *args, **kwargs)

    monkeypatch.setattr(git_review, "_git", handle_git)

    class Model:
        name = "test"
        calls = 0

        def complete(self, system, user, max_tokens):
            self.calls += 1
            if self.calls == 1:
                assert "print(compute(3))" not in user
                return ('{"requests":[{"kind":"search","term":"compute"},'
                        '{"kind":"search","term":"compute","path":"caller.py"},'
                        '{"kind":"search","term":"missing-symbol"},{"kind":"unknown"}],'
                        '"questions":[{"file":"api.py","line":2,"question":"Does a normal call now shift the value?"},'
                        '{"file":"api.py","line":42,"question":"Should an absent line be ignored?"}]}'), {}
            if self.calls == 2:
                assert "caller.py:1:from api import compute" in user
                assert "caller.py:2:print(compute(3))" in user
                return '```json\n{"requests":[{"kind":"read","path":"caller.py","line":2}]}\n```', {}
            assert "print(compute(3))" in user
            assert "unchanged result path" in user
            assert "uncommitted replacement" not in user
            assert "source unavailable" in user
            assert "Does a normal call now shift the value?" in user
            assert "Should an absent line be ignored?" not in user
            assert "An unsupported question is not a finding." in user
            return json.dumps({"findings": []}), {}

    model = Model()
    result = review_git(tmp_path, base, "HEAD", model, max_calls=3)
    assert result["status"] == "complete" and model.calls == 3
    assert result["investigation"]["source_count"] == 2
    assert result["investigation"]["base_revision"] == base
    assert result["investigation"]["calls"][0]["rejected"] == 1
    assert len(result["investigation"]["unavailable"]) == 1
    unscoped, scoped, *_ = result["investigation"]["lookups"]
    assert [match for match in unscoped["matches"] if match.startswith("caller.py:")] == [
        "caller.py:1:from api import compute",
    ]
    assert scoped["matches"] == ["caller.py:1:from api import compute", "caller.py:2:print(compute(3))"]


def test_review_git_infers_build_pins_for_a_changed_import(tmp_path):
    app, dependency = tmp_path / "app", tmp_path / "dependency"
    for checkout in (app, dependency):
        checkout.mkdir()

    def commit(checkout):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(checkout), *args], text=True).strip()

        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "snapshot")
        return git("rev-parse", "HEAD")

    (dependency / "engine").mkdir()
    module = dependency / "engine" / "api.py"
    module.write_text("Stable = 1\n")
    old = commit(dependency)
    subprocess.run(["git", "-C", str(dependency), "tag", "v1.0", old], check=True)
    module.write_text("Stable = 1\nFast = 2\n")
    new = commit(dependency)
    subprocess.run(["git", "-C", str(dependency), "tag", "v2.0", new], check=True)

    (app / "build.yml").write_text("engine:\n  cpu:\n    ref: v1.0\n  gpu:\n    ref: v2.0\n")
    caller = app / "run.py"
    caller.write_text("from engine.api import Stable\n")
    base = commit(app)
    caller.write_text("from engine.api import Stable, Fast\n")
    head = commit(app)

    class Model:
        name = "test"

        def complete(self, system, user, max_tokens):
            assert old in user and new in user
            assert "engine/cpu" in user
            return '{"findings":[]}', {}

    report = review_git(app, base, head, Model(), max_calls=1, dependency_sources={"engine": dependency})
    row, = report["versioned_import_candidates"]
    assert (row["profile"], row["member"], row["version"]) == ("engine/cpu", "Fast", "v1.0")
    assert row["present_members"] == ["Stable"]


def test_search_attaches_a_smaller_excerpt_when_context_is_tight(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    (tmp_path / "support.txt").write_text(("other detail " * 15 + "\n") * 12 + "release resource\n"
                                          + ("other detail " * 15 + "\n") * 12)
    changed = tmp_path / "example.txt"
    changed.write_text("before\n")
    git("add", ".")
    git("commit", "-qm", "base")
    changed.write_text("after\n")
    git("commit", "-qam", "head")
    patch = git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "HEAD^", "HEAD", "--")

    class Model:
        name = "test"

        def complete(self, system, user, max_tokens):
            if "requests array" in system:
                return '{"requests":[{"kind":"search","term":"release resource"}]}', {}
            assert "support.txt:13" in user
            assert "Pinned head source" in user
            assert "other detail" not in user
            return '{"findings":[]}', {}

    report = review_git(tmp_path, "HEAD^", "HEAD", Model(), max_calls=2,
                        max_input_chars=len(review_input(patch, "")) + 1500)
    assert report["status"] == "complete"
    assert report["investigation"]["source_count"] == 1
