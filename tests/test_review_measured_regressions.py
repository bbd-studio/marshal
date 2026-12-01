from hashlib import sha256
import json

import pytest

from marshal_core import cli
from marshal_core.review_api import ReviewEvidenceBundle
from marshal_core.review_measured_regressions import review_measured_regressions


PATCH = """diff --git a/reports.py b/reports.py
--- a/reports.py
+++ b/reports.py
@@ -1,2 +1,2 @@
 def render(entries):
-    return list(entries)
+    return entries
"""


def bundle():
    def check(identifier, head_status):
        return {
            "id": identifier,
            "title": "The returned collection is an independent copy",
            "base": {"status": "pass", "revision": "base", "definition_sha256": "a" * 64,
                     "evidence": "local fixture"},
            "head": {"status": head_status, "revision": "head", "definition_sha256": "a" * 64,
                     "evidence": "local fixture"},
        }

    return ReviewEvidenceBundle.model_validate({
        "repository": "example/reports", "base_revision": "base", "head_revision": "head",
        "patch_sha256": sha256(PATCH.encode()).hexdigest(),
        "checks": [check("mutable", "fail"), check("immutable", "pass")],
        "observations": [
            {"check_id": "mutable", "paths": ["reports.py"], "input": {"entries": ["first"]},
             "base": {"alias": False}, "head": {"alias": True},
             "contract": {"expected": "local-only-sentinel"}},
            {"check_id": "immutable", "paths": ["reports.py"], "input": {"entries": "first"},
             "base": {"alias": False}, "head": {"alias": False}},
        ],
    })


class FixtureModel:
    retry_events = []

    def __init__(self, findings=()):
        self.findings = findings
        self.requests = []

    def complete(self, system, user, max_tokens):
        self.requests.append(json.loads(user))
        return json.dumps({"findings": list(self.findings)}), {"prompt_tokens": 1}


def draft(**updates):
    return {
        "title": "Rendering aliases a mutable collection", "file": "reports.py", "line": 2,
        "severity": "mid", "trigger": "Render a mutable list and edit the returned collection.",
        "effect": "Editing the result changes the input list.",
        "evidence": "The changed return drops the list copy.", "fix": "Return a copy.",
        "check_ids": ["mutable"], **updates,
    }


def test_measured_review_keeps_exact_evidence_and_rejects_bad_references():
    model = FixtureModel([draft(), draft(check_ids=["immutable"]), draft(line=1), draft(check_ids=["absent"])])
    result = review_measured_regressions(PATCH, model, bundle())
    assert result["status"] == "degraded"
    assert result["rejected_findings"] == 3
    finding, = result["findings"]
    evidence = finding["measured_evidence"]["mutable"]
    assert evidence["input"] == {"entries": ["first"]}
    assert evidence["base"] == {"alias": False}
    assert evidence["head"] == {"alias": True}
    request, = model.requests
    assert "local-only-sentinel" not in request["related_source"]
    context = json.loads(request["related_source"])
    assert set(context["passing_controls"]) == {"immutable"}
    assert context["head_anchor_ranges"] == {"reports.py": [[2, 2]]}
    assert [item["reason"] for item in result["rejections"]] == [
        "invalid_check_ids", "outside_change", "invalid_check_ids",
    ]


def test_measured_review_skips_when_there_are_only_passing_controls_or_no_budget():
    model = FixtureModel()
    evidence = bundle()
    passing = evidence.model_copy(update={"checks": evidence.checks[1:], "observations": evidence.observations[1:]})
    assert review_measured_regressions(PATCH, model, passing)["status"] == "complete"
    result = review_measured_regressions(PATCH, model, evidence, max_input_chars=30)
    assert result["omitted_regressions"] == ["mutable"]
    assert result["error"] == "input_budget"
    assert model.requests == []


def test_measured_review_requires_matching_check_revisions():
    evidence = bundle().model_copy(update={"head_revision": "another"})
    with pytest.raises(ValueError, match="check.*revisions"):
        review_measured_regressions(PATCH, FixtureModel(), evidence)


def test_review_api_explains_measured_regressions_from_a_bundle(tmp_path, monkeypatch, capsys):
    from marshal_core import review_api

    patch = tmp_path / "patch.diff"
    patch.write_text(PATCH)
    evidence = tmp_path / "evidence.json"
    evidence.write_text(bundle().model_dump_json())
    requests = []

    class ChatModel(FixtureModel):
        def __init__(self, name, *args, **kwargs):
            super().__init__([draft()])
            self.name = name
            self.requests = requests

    monkeypatch.setattr(review_api, "ChatCompletionsModel", ChatModel)
    monkeypatch.setenv("MARSHAL_API_KEY", "test")
    args = ["review-api", str(patch), "--evidence-bundle", str(evidence), "--model", "fixture",
            "--base-url", "https://example.invalid", "--lens", "correctness", "--explain-measured-regressions"]
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(requests) == 2
    assert set(report["findings"][0]["measured_evidence"]) == {"mutable"}
