from hashlib import sha256
import json
import subprocess

from marshal_core.review_source_counterevidence import audit_pinned_findings


def test_counterevidence_requires_two_pinned_source_citations(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    source = tmp_path / "inventory.py"
    source.write_text("def available(row):\n    return row.stock > 0\n")
    git("add", "inventory.py")
    git("commit", "-qm", "base")
    source.write_text("def available(row):\n    return row.stock >= 0\n")
    git("commit", "-qam", "head")
    patch = git("diff", "HEAD^", "HEAD")
    source.write_text("uncommitted source should not be audited\n")
    report = {"patch_sha256": sha256(patch.encode()).hexdigest(), "findings": [
        {"key": "verified", "file": "inventory.py", "line": 2, "title": "Zero stock remains unavailable"},
        {"key": "wrong-quote", "file": "inventory.py", "line": 2, "title": "An unrelated claim"},
        {"key": "missing-base", "file": "inventory.py", "line": 2, "title": "Claimed preexisting"},
    ]}

    class Model:
        calls = 0

        def complete(self, system, user, max_tokens):
            self.calls += 1
            data = json.loads(user)
            assert data["source"]["head"]["inventory.py"]["2"] == "    return row.stock >= 0"
            assert data["source"]["base"]["inventory.py"]["2"] == "    return row.stock > 0"
            def decision(key, quote, verdict="refuted"):
                return {"key": key, "verdict": verdict, "reason": "Follow the returned comparison.",
                        "source": [{"side": "head", "file": "inventory.py", "line": 2, "quote": quote}]}
            return json.dumps({"decisions": [
                decision("verified", "return row.stock >= 0"),
                decision("wrong-quote", "return row.stock >= 0" if self.calls == 1 else "return False"),
                decision("missing-base", "return row.stock >= 0", "preexisting"),
            ]}), {}

    audit = audit_pinned_findings(tmp_path, "HEAD^", "HEAD", report, Model())
    assert [row["key"] for row in audit["decisions"]] == ["verified"]
    assert len(audit["decisions"][0]["reviewers"]) == 2
    assert len(report["findings"]) == 3
