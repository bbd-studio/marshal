import json
import subprocess

from marshal_core.review_git import review_git


def test_workflow_trace_resolves_the_consumer_on_both_pinned_revisions(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    worker = tmp_path / "worker.py"
    worker.write_text("def read_result(row):\n    return row['previous']\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    worker.write_text("# Consumer entry point\ndef read_result(row):\n    return row['current']\n")
    git("commit", "-qam", "head")
    worker.write_text("uncommitted replacement\n")

    class Model:
        name = "test"
        calls = 0

        def complete(self, system, user, max_tokens):
            self.calls += 1
            if self.calls == 1:
                assert "first consequential consumer" in system
                return json.dumps({"requests": [
                    {"kind": "search", "term": "read_result", "side": "head", "path": "worker.py"},
                ]}), {}
            if self.calls == 2:
                assert "worker.py:1:def read_result" in user
                assert "worker.py:2:def read_result" in user
                return '{"requests":[]}', {}
            assert "follow one concrete input" in user
            assert "return row['previous']" in user
            assert "return row['current']" in user
            assert "uncommitted replacement" not in user
            return '{"findings":[]}', {}

    result = review_git(tmp_path, base, "HEAD", Model(), max_calls=3, trace_workflows=True)
    lookup = next(row for row in result["investigation"]["lookups"] if "paired" in row)
    assert lookup["paired"]["side"] == "base"
    assert lookup["paired"]["matches"] == ["worker.py:1:def read_result(row):"]
    assert result["investigation"]["workflow_trace"] is True
