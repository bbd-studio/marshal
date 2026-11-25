import json
import subprocess

import marshal_core.review_git as git_review
from marshal_core.review_git import review_git


def test_review_git_discovers_an_unchanged_caller_from_the_pinned_tree(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    caller = tmp_path / "caller.py"
    caller.write_text("from api import compute\nprint(compute(3))\n")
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
                        '{"kind":"search","term":"missing-symbol"},{"kind":"unknown"}]}'), {}
            if self.calls == 2:
                assert "caller.py:1:from api import compute" in user
                return '{"requests":[{"kind":"read","path":"caller.py","line":2}]}', {}
            assert "print(compute(3))" in user
            assert "uncommitted replacement" not in user
            assert "source unavailable" in user
            return json.dumps({"findings": []}), {}

    model = Model()
    result = review_git(tmp_path, base, "HEAD", model, max_calls=3)
    assert result["status"] == "complete" and model.calls == 3
    assert result["investigation"]["source_count"] == 1
    assert result["investigation"]["base_revision"] == base
    assert result["investigation"]["calls"][0]["rejected"] == 1
    assert len(result["investigation"]["unavailable"]) == 1
