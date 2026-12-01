import json

import pytest

from marshal_core import cli, review_api
from marshal_core.review_empty import recheck_empty_review


PATCH = """diff --git a/preferences.py b/preferences.py
--- a/preferences.py
+++ b/preferences.py
@@ -1,2 +1,3 @@
 def restore(enabled, saved):
-    return saved
+    if enabled:
+        return saved
"""

FINDING = {
    "title": "Disabled option skips settings restoration", "file": "preferences.py", "line": 2,
    "severity": "mid", "trigger": "Restore saved preferences with the option disabled.",
    "effect": "The restore method returns None instead of restoring the saved object.",
    "evidence": "The changed guard skips the previous unconditional return.", "fix": "Restore in both states.",
}


@pytest.mark.parametrize("already_found", [False, True])
def test_cli_rechecks_only_empty_reviews(tmp_path, monkeypatch, capsys, already_found):
    path = tmp_path / "patch.diff"
    path.write_text(PATCH)
    calls = []

    class Model:
        retry_events = []

        def __init__(self, name, *args, **kwargs):
            self.name = name

        def complete(self, system, user, max_tokens):
            calls.append(system)
            findings = [FINDING] if already_found or len(calls) == 2 else []
            return json.dumps({"findings": findings}), {"prompt_tokens": 2}

    monkeypatch.setattr(review_api, "ChatCompletionsModel", Model)
    monkeypatch.setenv("MARSHAL_API_KEY", "test")
    assert cli.main(["review-api", str(path), "--model", "stub", "--base-url", "https://example.invalid",
                     "--lens", "correctness", "--recheck-empty"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [item["title"] for item in report["findings"]] == [FINDING["title"]]
    assert len(calls) == (1 if already_found else 2)
    if already_found:
        assert "empty_review_recheck" not in report
    else:
        assert report["empty_review_recheck"]["usage"] == {"prompt_tokens": 2}
        assert report["findings"][0]["source"] == "functional-coverage"


@pytest.mark.parametrize("quote", ["if enabled:", "if (enabled):"])
def test_severe_draft_requires_exact_quotes_from_both_revisions(quote):
    class Model:
        def complete(self, system, user, max_tokens):
            request = json.loads(user)
            if "Severe drafts to verify" not in request["related_source"]:
                response = {"findings": [{**FINDING, "severity": "high"}]}
            else:
                data = json.loads(request["related_source"].split("Severe drafts to verify:\n")[1])
                response = {"confirmed": [{"key": data[0]["key"], "base_quote": "return saved", "head_quote": quote}]}
            return json.dumps(response), {"prompt_tokens": 2}

    review = recheck_empty_review(PATCH, "", Model(), 10_000)
    assert review["status"] == "complete"
    assert len(review["findings"]) == int(quote == "if enabled:")
    assert len(review["unconfirmed_severe"]) == int(quote != "if enabled:")
