import json
from hashlib import sha256
from io import StringIO
import subprocess

import httpx
import pytest

from marshal_core import cli
from marshal_core.review_api import (
    OBSERVATION_CHECK_POLICY, OBSERVATION_CONTEXT, ChatCompletionsModel,
    ReviewEvidenceBundle, ReviewObservations, review_patch,
)
from marshal_core.review_checks import (
    CheckEvidence, JUnitBaseNotApplicable, compare_checks, junit_check_evidence,
)
from marshal_core.review_patch_locations import patch_locations
from marshal_core.review_patch_units import hunk_units, review_input


PATCH = "diff --git a/demo.py b/demo.py\n--- a/demo.py\n+++ b/demo.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
FINDING = {
    "title": "Default changes",
    "file": "demo.py",
    "line": 1,
    "severity": "mid",
    "trigger": "The caller omits x",
    "effect": "The caller observes 2",
    "evidence": "The patch assigns x = 2",
    "fix": "Preserve the previous default",
}


def reply(findings):
    return httpx.Response(200, json={
        "choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"findings": findings}),
        }}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    })


def test_review_preserves_distinct_nearby_candidates_and_failed_lens():
    def handle(request):
        assert request.url == "https://review.example/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key"
        payload = json.loads(request.content)
        assert payload["max_tokens"] == 4700
        assert json.loads(payload["messages"][1]["content"]) == {
            "patch": PATCH, "related_source": "x is part of the public configuration",
        }
        prompt = payload["messages"][0]["content"]
        if "Trace changed values" in prompt:
            return reply([FINDING, {"title": "invalid"}])
        if "public caller contracts" in prompt:
            return reply([FINDING, FINDING | {"title": "Another issue", "line": 2}])
        return httpx.Response(503, text="upstream diagnostic test-key")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        result = review_patch(PATCH, model, context="x is part of the public configuration")

    assert result["status"] == "degraded"
    assert [lens["status"] for lens in result["calls"]] == ["degraded", "complete", "degraded"]
    assert result["calls"][0]["rejected_findings"] == 1
    assert result["calls"][2]["error"] == "provider HTTP 503"
    assert len(result["findings"]) == 3
    assert len(result["aggregation"]["groups"]) == 2
    assert sorted(group["support"] for group in result["aggregation"]["groups"]) == [1, 2]


def test_limits_fail_before_calling_provider():
    def unexpected(_):
        pytest.fail("provider must not be called")

    with httpx.Client(transport=httpx.MockTransport(unexpected)) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        with pytest.raises(ValueError, match="character limit"):
            review_patch(PATCH, model, max_input_chars=20)


def test_review_bundle_routes_pinned_dependency_and_runtime_evidence(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MARSHAL_API_KEY", "test-key")
    monkeypatch.setenv("MARSHAL_MODEL", "test-model")
    monkeypatch.setenv("MARSHAL_API_BASE_URL", "https://review.example/v1")
    other = PATCH.replace("demo.py", "other.py")
    patch = tmp_path / "change.diff"
    patch.write_text(PATCH + other)
    evidence = tmp_path / "evidence.json"
    text = "def build(): pass"
    payload = {
        "repository": "org/repo", "patch_sha256": sha256(patch.read_bytes()).hexdigest(),
        "base_revision": "old", "head_revision": "new",
        "sources": [{"repository": "org/dependency", "revision": "v1", "role": "dependency",
                     "path": "loader.py", "start_line": 11, "sha256": sha256(text.encode()).hexdigest(),
                     "text": text, "paths": ["demo.py"]}],
        "observations": [{"input": {"start": True}, "base": "started", "head": "failed",
                          "environment": {"backend": "cpu"}, "paths": ["demo.py"]}],
    }
    evidence.write_text(json.dumps(payload))

    def post(url, **request):
        prompt, data = request["json"]["messages"]
        assert "Prioritize supported failures" in prompt["content"]
        unit = json.loads(data["content"])
        if "other.py" in unit["patch"]:
            assert unit["related_source"] == ""
            response = reply([])
        else:
            assert "org/dependency@v1/loader.py:11" in unit["related_source"]
            assert '"environment": {"backend": "cpu"}' in unit["related_source"]
            response = reply([FINDING, FINDING | {"title": "Startup failure", "severity": "high"}])
        response.request = httpx.Request("POST", url)
        return response

    monkeypatch.setattr(httpx, "post", post)
    assert cli.main(["review-api", str(patch), "--evidence-bundle", str(evidence),
                     "--scope", "file", "--lens", "correctness", "--prioritize-impact"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["evidence"]["units"] == [1, 0]
    assert [finding["severity"] for finding in result["findings"]] == ["high", "mid"]
    payload["sources"][0]["text"] = "unverified replacement"
    with pytest.raises(ValueError, match="SHA-256"):
        ReviewEvidenceBundle.model_validate(payload)


def test_review_evidence_from_local_repositories_keeps_verified_impact_without_model_findings(
    tmp_path, monkeypatch, capsys,
):
    def checkout(name, content):
        root = tmp_path / name
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        path = root / "source.py"
        commits = []
        for text in content:
            path.write_text(text)
            subprocess.run(["git", "-C", str(root), "add", "source.py"], check=True)
            subprocess.run(["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                            "commit", "-qm", "snapshot"], check=True)
            commits.append(subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip())
        return commits

    base, head = checkout("app", ["base\n", "head\n"])
    dependency, = checkout("dep", ["first\nsecond\n"])
    diff = tmp_path / "change.diff"
    diff.write_text(PATCH)
    manifest = tmp_path / "manifest.json"
    fixtures = tmp_path / "fixtures.json"
    manifest.write_text(json.dumps({
        "repository": "org/app", "base_revision": base, "head_revision": head,
        "checkouts": {"org/app": "app", "org/dep": "dep"},
        "sources": [{"repository": "org/dep", "role": "dependency", "revision": dependency,
                     "path": "source.py", "start_line": 2, "end_line": 2, "paths": ["demo.py"]}],
    }))
    fixtures.write_text(json.dumps({
        "patch_sha256": sha256(diff.read_bytes()).hexdigest(), "base_revision": base, "head_revision": head,
        "definition_sha256": "a" * 64,
        "fixtures": [{"input": {"x": 0}, "paths": ["demo.py"],
                      "environment": {"backend": "cpu"}, "impact": "workflow_blocked",
                      "check": {"id": "cpu-run", "title": "CPU run must return a value", "expected": 1,
                                "base": {"status": "observed", "value": 1},
                                "head": {"status": "raised", "exception_type": "AttributeError"}}}],
    }))
    assert cli.main(["review-evidence", str(diff), str(manifest), "--value-fixtures", str(fixtures)]) == 0
    bundle = ReviewEvidenceBundle.model_validate_json(capsys.readouterr().out)
    assert bundle.sources[0].text == "second\n"
    assert bundle.sources[0].revision == dependency
    with httpx.Client(transport=httpx.MockTransport(lambda _: reply([]))) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        result = review_patch(PATCH, model, evidence=bundle, lenses=("correctness",), prioritize_impact=True)
    assert result["findings"] == []
    failure, = result["verified_regressions"]
    assert failure["check_id"] == "cpu-run" and failure["impact"] == "workflow_blocked"
    assert failure["environment"] == {"backend": "cpu"}


def test_review_cli_sends_patch_bound_observations_and_records_provenance(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.setenv("MARSHAL_API_KEY", "test-key")
    monkeypatch.setenv("MARSHAL_MODEL", "test-model")
    monkeypatch.setenv("MARSHAL_API_BASE_URL", "https://review.example/v1")
    diff = tmp_path / "change.diff"
    diff.write_text(PATCH)
    source = tmp_path / "source.txt"
    source.write_text("Related source")
    records = tmp_path / "observations.json"
    payload = {
        "patch_sha256": sha256(PATCH.encode()).hexdigest(),
        "base_revision": "old",
        "head_revision": "new",
        "observations": [{"input": {"flags": []}, "base": None, "head": 2}],
    }
    records.write_text(json.dumps(payload))

    def post(url, **request):
        assert url == "https://review.example/v1/chat/completions"
        data = json.loads(request["json"]["messages"][1]["content"])
        context = "Related source\n\n" + OBSERVATION_CONTEXT + json.dumps(payload["observations"])
        assert data == {"patch": PATCH, "related_source": context}
        response = reply([FINDING])
        response.request = httpx.Request("POST", url)
        return response

    monkeypatch.setattr(httpx, "post", post)
    assert cli.main(
        ["review-api", str(diff), "--context", str(source),
         "--observations", str(records), "--lens", "correctness"]
    ) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(report["calls"]) == 1
    assert report["observations"] == {
        "sha256": sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
        "base_revision": "old",
        "head_revision": "new",
        "count": 1,
    }


def test_review_observation_conflicts_fail_before_calling_provider():
    class NoCalls:
        def complete(self, *args):
            pytest.fail("provider must not be called")

    observations = ReviewObservations(
        patch_sha256=sha256(PATCH.encode()).hexdigest(),
        base_revision="before", head_revision="after",
        observations=[{"input": {}, "base": 1, "head": 2}],
    )
    junit = "<testsuite><testcase classname='Test' name='example'/></testsuite>".encode()
    checks = junit_check_evidence(
        PATCH, junit, junit, base_revision="before", head_revision="different",
        definition_sha256="a" * 64,
    )
    with pytest.raises(ValueError, match="different patch"):
        review_patch(PATCH + "\n", NoCalls(), observations=observations)
    with pytest.raises(ValueError, match="same base and head revisions"):
        review_patch(PATCH, NoCalls(), observations=observations, checks=checks)
    with pytest.raises(ValueError, match="character limit"):
        review_patch(PATCH, NoCalls(), observations=observations, max_input_chars=150)
    observations.observations[0].paths = ["missing.py"]
    with pytest.raises(ValueError, match="absent from the patch: missing.py"):
        review_patch(PATCH, NoCalls(), observations=observations)


def test_review_cli_links_only_local_statuses_to_the_matching_observation(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.setenv("MARSHAL_API_KEY", "test-key")
    monkeypatch.setenv("MARSHAL_MODEL", "test-model")
    monkeypatch.setenv("MARSHAL_API_BASE_URL", "https://review.example/v1")
    patch = tmp_path / "change.diff"
    patch.write_text(PATCH)
    prior = b"<testsuite><testcase name='check'><failure message='local trace'/></testcase></testsuite>"
    current = b"<testsuite><testcase name='check'/></testsuite>"
    checks = junit_check_evidence(
        PATCH, prior, current, base_revision="old", head_revision="new", definition_sha256="a" * 64,
    )
    check_file = tmp_path / "checks.json"
    check_file.write_text(checks.model_dump_json())
    records = tmp_path / "observations.json"
    row = {"input": {"size": 0}, "base": {"raised": "ValueError"}, "head": {"returned": 2}}
    unlinked = {"input": {"size": 3}, "base": 1, "head": 1}
    observations = ReviewObservations(
        patch_sha256=checks.patch_sha256, base_revision="old", head_revision="new",
        observations=[{**row, "check_id": checks.checks[0].id}, unlinked],
    )
    records.write_text(observations.model_dump_json())

    def post(url, **kwargs):
        request = json.loads(kwargs["json"]["messages"][1]["content"])
        header = (OBSERVATION_CONTEXT + "Some observations include a local contract check. "
                  + OBSERVATION_CHECK_POLICY)
        body = [{**row, "local_check": {"base": "fail", "head": "pass", "comparison": "fixed"}},
                unlinked]
        assert request["related_source"] == header + json.dumps(body)
        response = reply([])
        response.request = httpx.Request("POST", url)
        return response

    monkeypatch.setattr(httpx, "post", post)
    cmd = ["review-api", str(patch), "--observations", str(records),
           "--checks", str(check_file), "--lens", "correctness"]
    assert cli.main(cmd) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["checks"]["comparisons"][0]["status"] == "fixed"
    assert "local trace" in result["checks"]["comparisons"][0]["base"]["evidence"]
    assert result["observations"]["linked_check_rows"] == 1


def test_review_rejects_unknown_and_incomparable_observation_links_before_provider():
    class NoCalls:
        def complete(self, *args):
            pytest.fail("provider must not be called")

    skipped = b"<testsuite><testcase name='check'><skipped/></testcase></testsuite>"
    passed = b"<testsuite><testcase name='check'/></testsuite>"
    checks = junit_check_evidence(
        PATCH, skipped, passed, base_revision="old", head_revision="new",
        definition_sha256="b" * 64,
    )
    observed = ReviewObservations(
        patch_sha256=checks.patch_sha256, base_revision="old", head_revision="new",
        observations=[{"input": {}, "base": None, "head": 3, "check_id": "unknown"}],
    )
    with pytest.raises(ValueError, match="check ID 'unknown' is absent"):
        review_patch(PATCH, NoCalls(), checks=checks, observations=observed)
    observed.observations[0].check_id = checks.checks[0].id
    with pytest.raises(ValueError, match="is incomparable"):
        review_patch(PATCH, NoCalls(), checks=checks, observations=observed)


def test_review_cli_uses_same_fixture_for_observation_and_local_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MARSHAL_API_KEY", "test-key")
    monkeypatch.setenv("MARSHAL_MODEL", "test-model")
    monkeypatch.setenv("MARSHAL_API_BASE_URL", "https://review.example/v1")
    diff = tmp_path / "change.diff"
    diff.write_text(PATCH)
    path = tmp_path / "fixtures.json"
    returned_null = {"status": "observed", "value": None}
    raised = {"status": "raised", "exception_type": "ValueError", "cause_types": []}
    private_result = {"status": "error", "evidence": "local check harness trace"}
    fixtures = {
        "patch_sha256": sha256(PATCH.encode()).hexdigest(),
        "base_revision": "old", "head_revision": "new", "definition_sha256": "c" * 64,
        "fixtures": [
            {"input": {"size": 0}, "paths": ["demo.py"], "check": {
                "id": "null", "title": "Null remains valid", "expected": None,
                "base": returned_null, "head": raised,
            }},
            {"input": {"size": 1}, "check": {
                "id": "harness", "title": "Unavailable harness",
                "expected": None, "base": private_result, "head": returned_null,
            }},
        ],
    }
    path.write_text(json.dumps(fixtures))
    received = []

    def post(url, **kwargs):
        contents = json.loads(kwargs["json"]["messages"][1]["content"])
        context = contents["related_source"]
        prefix = (OBSERVATION_CONTEXT + "A local contract check is attached to each observation. "
                  + OBSERVATION_CHECK_POLICY)
        assert context.startswith(prefix)
        received.extend(json.loads(context.removeprefix(prefix)))
        response = reply([])
        response.request = httpx.Request("POST", url)
        return response

    monkeypatch.setattr(httpx, "post", post)
    argv = ["review-api", str(diff), "--value-fixtures", str(path), "--lens", "correctness"]
    assert cli.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert received == [{
        "input": {"size": 0}, "base": returned_null, "head": raised,
        "local_check": {"base": "pass", "head": "fail", "comparison": "regression"},
    }]
    assert report["checks"]["regressions"] == ["null"]
    assert report["checks"]["incomparable"] == ["harness"]
    assert report["checks"]["comparisons"][1]["base"]["evidence"] == private_result["evidence"]
    diff.write_text(PATCH + "\n")
    assert cli.main(argv) != 0
    assert len(received) == 1
    assert "value fixtures refer to a different patch" in capsys.readouterr().out


def test_fixture_feedback_uses_results_instead_of_matching_inputs(tmp_path, capsys):
    patch, path, feedback = [tmp_path / name for name in (
        "change.diff", "fixtures.json", "feedback.json",
    )]
    patch.write_text(PATCH)
    both = {"left": True, "right": True}
    retry = {"left": False, "right": True}

    def record(check_id, input_row, target, expected, base, head, when="head_pass"):
        return {"input": input_row, "verify": {"priority_case": target, "when": when}, "check": {
            "id": check_id, "title": check_id, "expected": expected,
            "base": {"status": "observed", "value": base}, "head": head,
        }}

    path.write_text(json.dumps({
        "patch_sha256": sha256(PATCH.encode()).hexdigest(), "base_revision": "old",
        "head_revision": "new", "definition_sha256": "c" * 64, "fixtures": [
            record("left-hit", both, 0, "left", "allowed",
                   {"status": "observed", "value": "left"}, when="fixed"),
            record("right-masked", both, 1, "right", "allowed",
                   {"status": "observed", "value": "left"}),
            record("retry", retry, 1, "right", "allowed",
                   {"status": "error", "evidence": "runner unavailable"}),
        ],
    }))
    assert cli.main(["fixture-feedback", str(patch), str(path)]) == 0
    output = capsys.readouterr().out
    assert json.loads(output) == [{"input": both, "verified": [0]}]
    feedback.write_text(output)
    domain, targets = tmp_path / "domain.json", tmp_path / "targets.json"
    domain.write_text(json.dumps({"left": [False, True], "right": [False, True]}))
    targets.write_text(json.dumps([{"left": True}, {"right": True}]))
    assert cli.main(["continue-test-inputs", str(domain), "--priority-cases", str(targets),
                     "--observations", str(feedback)]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned["cases"] == [retry]
    assert planned["unverified_priority_cases"] == [1]


def test_fixture_feedback_retries_only_targets_without_a_completed_check(tmp_path, capsys):
    patch, path = tmp_path / "change.diff", tmp_path / "fixtures.json"
    patch.write_text(PATCH)
    inputs = {"left": True, "right": True}

    def record(check_id, target, outcome):
        return {"input": inputs, "verify": {"priority_case": target, "when": "head_pass"},
                "check": {"id": check_id, "title": check_id, "expected": True,
                          "base": {"status": "observed", "value": False}, "head": outcome}}

    retries = record("incomplete", 1, {"status": "error", "evidence": "runner was interrupted"})
    base = {"patch_sha256": sha256(PATCH.encode()).hexdigest(),
            "base_revision": "old", "head_revision": "new", "definition_sha256": "d" * 64,
            "fixtures": [record("finished", 0, {"status": "observed", "value": True}), retries]}
    path.write_text(json.dumps(base))
    assert cli.main(["fixture-feedback", str(patch), str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == [{"input": inputs, "verified": [0], "retry": [1]}]

    base["fixtures"].append(record("replayed", 1, {"status": "observed", "value": False}))
    path.write_text(json.dumps(base))
    assert cli.main(["fixture-feedback", str(patch), str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == [{"input": inputs, "verified": [0]}]


def test_file_scope_routes_observations_by_paths_including_renames_and_deletions():
    rename = (
        "diff --git a/old name.py b/new name.py\n"
        "similarity index 100%\nrename from old name.py\nrename to new name.py\n"
    )
    deleted = (
        "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n"
        "--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-old = 1\n"
    )
    mode = "diff --git a/with space b/with space\nold mode 100644\nnew mode 100755\n"
    patch = PATCH + rename + deleted + mode
    records = [
        {"input": "all units", "base": 1, "head": 2},
        {"input": "source pair", "base": 1, "head": 2, "paths": ["demo.py", "old name.py"]},
        {"input": "deleted", "base": 1, "head": None, "paths": ["gone.py"]},
        {"input": "file mode", "base": False, "head": True, "paths": ["with space"]},
    ]
    observations = ReviewObservations(
        patch_sha256=sha256(patch.encode()).hexdigest(),
        base_revision="old", head_revision="new", observations=records,
    )
    received = {}

    def handle(request):
        content = json.loads(json.loads(request.content)["messages"][1]["content"])
        rows = json.loads(content["related_source"].removeprefix(OBSERVATION_CONTEXT))
        assert all("paths" not in row for row in rows)
        received[content["patch"]] = [row["input"] for row in rows]
        return reply([])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        report = review_patch(patch, model, scope="file", lenses=("correctness",),
                              observations=observations)
    assert received == {
        PATCH: ["all units", "source pair"], rename: ["all units", "source pair"],
        deleted: ["all units", "deleted"], mode: ["all units", "file mode"],
    }
    assert [(row["unit"], row["count"]) for row in report["observations"]["units"]] == [
        (1, 2), (2, 2), (3, 2), (4, 2),
    ]
    assert report["observations"]["count"] == 4


def test_hunk_budget_uses_only_observations_for_the_candidate_unit():
    other = PATCH.replace("demo.py", "other.py").replace("+x = 2", "+" + "z" * 280)
    patch = PATCH + other
    row = {"input": "long observation", "base": "a" * 600, "head": 1}
    observed = ReviewObservations(
        patch_sha256=sha256(patch.encode()).hexdigest(),
        base_revision="old", head_revision="new",
        observations=[{**row, "paths": ["demo.py"]}],
    )
    measured = OBSERVATION_CONTEXT + json.dumps([row])
    limit = len(review_input(PATCH, measured))
    received = {}

    def handle(request):
        content = json.loads(request.content)["messages"][1]["content"]
        assert len(content) <= limit
        user = json.loads(content)
        received[user["patch"]] = user["related_source"]
        return reply([])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        report = review_patch(patch, model, scope="hunk", lenses=("correctness",),
                              observations=observed, max_input_chars=limit, max_calls=2)
        assert received == {PATCH: measured, other: ""}
        assert report["observations"]["units"][1]["count"] == 0
        untagged = observed.model_copy(update={"observations": [
            observed.observations[0].model_copy(update={"paths": []}),
        ]})
        with pytest.raises(ValueError, match="single hunk"):
            review_patch(patch, model, scope="hunk", lenses=("correctness",),
                         observations=untagged, max_input_chars=limit, max_calls=2)


@pytest.mark.parametrize(("base_url", "thinking_field", "expected"), [
    ("https://review.example/v1", "enable_thinking", False),
    ("https://api.deepseek.com", "thinking", {"type": "disabled"}),
])
def test_output_limit_keeps_token_usage(base_url, thinking_field, expected):
    def handle(request):
        payload = json.loads(request.content)
        assert payload[thinking_field] == expected
        assert {"thinking", "enable_thinking"} & payload.keys() == {thinking_field}
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "length"}],
            "usage": {"completion_tokens": 8,
                      "prompt_tokens_details": {"cached_tokens": 3},
                      "completion_tokens_details": {"reasoning_tokens": 7}},
        })

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = ChatCompletionsModel("mock", base_url, "test-key",
                                     disable_thinking=True, client=client)
        result = review_patch(PATCH, model, lenses=("correctness",), max_output_tokens=8)
    assert result["status"] == "degraded"
    call, = result["calls"]
    assert call["usage"] == {"completion_tokens": 8, "cached_input_tokens": 3, "reasoning_tokens": 7}
    assert call["error"] == "provider did not complete generation (length)"


@pytest.mark.parametrize("findings", [[], [FINDING]])
def test_provider_array_preserves_valid_findings(findings):
    response = httpx.MockTransport(lambda _: httpx.Response(200, json={
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(findings)}}],
    }))
    with httpx.Client(transport=response) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        result = review_patch(PATCH, model, lenses=("correctness",))
    assert result["status"] == "complete"
    assert result["calls"][0]["response_shape"] == "array"
    assert len(result["findings"]) == len(findings)


def test_provider_root_cache_count_is_recorded():
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={
        "choices": [{"finish_reason": "stop", "message": {"content": '{"findings":[]}'}}],
        "usage": {"prompt_tokens": 12, "prompt_cache_hit_tokens": 8,
                  "completion_tokens_details": {"reasoning_tokens": None}},
    }))
    with httpx.Client(transport=transport) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        result = review_patch(PATCH, model, lenses=("correctness",))
    assert result["calls"][0]["usage"] == {"prompt_tokens": 12, "cached_input_tokens": 8}


def test_file_scope_covers_each_file_and_enforces_planned_call_limit():
    other = PATCH.replace("demo.py", "other.py")
    seen = []

    def handle(request):
        payload = json.loads(request.content)
        seen.append(json.loads(payload["messages"][1]["content"])["patch"])
        return reply([])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        with pytest.raises(ValueError, match="call limit"):
            review_patch(PATCH + other, model, scope="file", max_calls=1)
        assert seen == []
        result = review_patch(PATCH + other, model, scope="file", lenses=("correctness",),
                              max_calls=2)
    assert sorted(seen) == sorted([PATCH, other])
    assert result["status"] == "complete"
    assert [call["unit"] for call in result["calls"]] == [1, 2]


def test_review_api_cli_reads_stdin_and_returns_partial_result(monkeypatch, capsys):
    monkeypatch.setenv("MARSHAL_API_KEY", "test-key")
    monkeypatch.setenv("MARSHAL_MODEL", "mock")
    monkeypatch.setenv("MARSHAL_API_BASE_URL", "https://review.example/v1")
    monkeypatch.setattr("sys.stdin", StringIO(PATCH))
    monkeypatch.setattr(httpx, "post", lambda url, **_: httpx.Response(
        429, request=httpx.Request("POST", url),
    ))
    assert cli.main(["review-api", "-", "--lens", "correctness"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "degraded"
    assert report["calls"][0]["error"] == "provider HTTP 429"


def test_executed_checks_preserve_regressions_when_the_provider_fails(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("MARSHAL_API_KEY", "test-key")
    monkeypatch.setenv("MARSHAL_MODEL", "mock")
    monkeypatch.setenv("MARSHAL_API_BASE_URL", "https://review.example/v1")
    monkeypatch.setattr(httpx, "post", lambda url, **_: httpx.Response(
        503, request=httpx.Request("POST", url),
    ))
    monkeypatch.setattr("sys.stdin", StringIO(PATCH))
    old = {"revision": "base", "definition_sha256": "a" * 64, "status": "pass", "evidence": "fixture passed"}
    new = {**old, "revision": "head", "status": "fail", "evidence": "expected 1, got 2"}
    checks = {
        "patch_sha256": sha256(PATCH.encode()).hexdigest(),
        "checks": [
            {"id": "test-value", "title": "Value mismatch", "base": old, "head": new},
            {"id": "existing", "title": "Existing failure",
             "base": {**old, "status": "fail", "evidence": "raised TypeError",
                      "outcome": {"kind": "raised", "exception_type": "TypeError"}},
             "head": {**new, "outcome": {"kind": "returned"}}},
            {"id": "existing-mismatched", "title": "Different failing test",
             "base": {**old, "status": "fail"}, "head": {**new, "definition_sha256": "b" * 64}},
            {"id": "changed-input", "title": "Different configuration", "base": old,
             "head": {**new, "definition_sha256": "b" * 64}},
            {"id": "skipped-head", "title": "Skipped check", "base": old,
             "head": {**new, "status": "skipped"}},
            {"id": "new-export", "title": "Export drops a row", "head": new,
             "base": {**old, "status": "not_applicable", "evidence": "no export on base"}},
            {"id": "new-export-different-definition", "title": "Different export input",
             "base": {**old, "status": "not_applicable", "evidence": "no export on base"},
             "head": {**new, "definition_sha256": "b" * 64}},
            {"id": "same-revision", "title": "Repeated revision", "head": new,
             "base": {**old, "revision": "head", "status": "not_applicable"}},
        ],
    }
    path = tmp_path / "checks.json"
    path.write_text(json.dumps(checks))
    assert cli.main(["review-api", "-", "--lens", "correctness", "--checks", str(path)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "degraded"
    assert report["findings"] == []
    assert report["checks"]["regressions"] == ["test-value"]
    assert report["checks"]["newly_applicable_failures"] == ["new-export"]
    assert report["checks"]["persistent_failures"] == ["existing"]
    assert report["checks"]["outcome_changes"] == ["existing"]
    assert report["checks"]["incomparable"] == [
        "existing-mismatched", "changed-input", "skipped-head",
        "new-export-different-definition", "same-revision",
    ]


def test_reject_check_evidence_bound_to_a_different_patch():
    evidence = CheckEvidence(patch_sha256="a" * 64, checks=[])
    model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key")
    with pytest.raises(ValueError, match="different patch"):
        review_patch(PATCH, model, checks=evidence)


def test_trace_asks_only_the_edge_lens_and_retains_findings_with_an_invalid_entry():
    entry = {"file": "demo.py", "input": "x omitted", "base_result": "1", "head_result": "2"}

    def handle(request):
        payload = json.loads(request.content)
        prompt = payload["messages"][0]["content"]
        edge = "Check normal boundary inputs" in prompt
        assert ("return a coverage array" in prompt) == edge
        if edge:
            return httpx.Response(200, json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                    "findings": [FINDING], "coverage": [entry, {"file": "broken"}],
                })}}],
            })
        return reply([])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        result = review_patch(PATCH, model, trace_edge_cases=True)
    assert len(result["calls"]) == 3
    assert result["status"] == "complete"
    assert "behavior_trace" not in result["calls"][0]
    assert result["calls"][2]["behavior_trace"] == {"status": "invalid", "entries": [entry]}
    assert [finding["title"] for finding in result["findings"]] == [FINDING["title"]]


def test_missing_trace_is_distinct_from_reported_empty_trace():
    with httpx.Client(transport=httpx.MockTransport(lambda _: reply([FINDING]))) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        result = review_patch(PATCH, model, lenses=("edge-cases",), trace_edge_cases=True)
    assert result["calls"][0]["behavior_trace"] == {"status": "missing", "entries": []}
    assert len(result["findings"]) == 1


def test_checks_junit_pairs_results_and_requires_explicit_new_applicability(tmp_path, capsys):
    patch = tmp_path / "change.diff"
    patch.write_text(PATCH)
    old = tmp_path / "base.xml"
    new = tmp_path / "head.xml"
    old.write_text("""<testsuite>
      <testcase classname="bench" name="regression"/>
      <testcase classname="bench" name="removed"/>
      <testcase classname="bench" name="start_error"><error/></testcase>
      <testcase classname="bench" name="skipped"><skipped/></testcase>
    </testsuite>""")
    new.write_text("""<testsuites xmlns="urn:junit"><testsuite>
      <testcase classname="bench" name="regression"><failure message="lost the first row"/></testcase>
      <testcase classname="bench" name="added"><failure/></testcase>
      <testcase classname="bench" name="start_error"/>
      <testcase classname="bench" name="new_supported"><failure message="wrong result"/></testcase>
      <testcase classname="bench" name="skipped"><failure/></testcase>
    </testsuite></testsuites>""")
    declaration = tmp_path / "applicability.json"
    declaration.write_text(json.dumps([
        {"classname": "bench", "name": "new_supported", "reason": "Introduced by the patch"},
    ]))
    assert cli.main(["checks-junit", str(patch), "--base-report", str(old),
                     "--head-report", str(new), "--base-revision", "base", "--head-revision",
                     "head", "--definition-sha256", "a" * 64,
                     "--base-not-applicable", str(declaration)]) == 0
    evidence = CheckEvidence.model_validate_json(capsys.readouterr().out)
    assert evidence.patch_sha256 == sha256(PATCH.encode()).hexdigest()
    statuses = {row["title"]: row["status"] for row in compare_checks(evidence.checks)["comparisons"]}
    assert statuses == {"bench::added": "incomparable", "bench::regression": "regression",
                        "bench::removed": "incomparable", "bench::start_error": "incomparable",
                        "bench::skipped": "incomparable",
                        "bench::new_supported": "newly_applicable_failure"}
    regression = next(check for check in evidence.checks if check.title == "bench::regression")
    assert "lost the first row" in regression.head.evidence
    added = next(check for check in evidence.checks if check.title == "bench::new_supported")
    assert "Introduced by the patch" in added.base.evidence


def test_junit_rejects_applicability_declarations_that_conflict_with_reports():
    base = b'<testsuite><testcase name="recorded"/><testcase name="error"><error/></testcase></testsuite>'
    head = b'<testsuite><testcase name="recorded"/><testcase name="error"/></testsuite>'
    for name, expected in (("recorded", "contradicts"), ("error", "contradicts"), ("typo", "missing head")):
        with pytest.raises(ValueError, match=expected):
            junit_check_evidence(PATCH, base, head, base_revision="base", head_revision="head",
                                 definition_sha256="a" * 64, base_not_applicable=[
                                     JUnitBaseNotApplicable(name=name, reason="new check"),
                                 ])


def test_junit_duplicate_ids_fail_before_results_are_paired():
    xml = b'<testsuite><testcase name="same"/><testcase name="same"/></testsuite>'
    with pytest.raises(ValueError, match="duplicate JUnit"):
        junit_check_evidence(PATCH, xml, xml, base_revision="base", head_revision="head",
                             definition_sha256="a" * 64)


def test_location_metadata_retains_findings_outside_the_review_unit():
    first = (
        'diff --git a/demo.py b/demo.py\n--- a/demo.py\n+++ b/demo.py\n'
        '@@ -2,2 +2,2 @@\n unchanged\n-x = 1\n+x = 2\n'
    )
    second = PATCH.replace("demo.py", "other.py")
    findings = [
        FINDING | {"line": 3},
        FINDING | {"line": 2},
        FINDING | {"line": 1},
        FINDING | {"file": "other.py"},
        FINDING | {"line": None},
    ]
    transport = httpx.MockTransport(lambda request: reply(
        findings if "unchanged" in json.loads(request.content)["messages"][1]["content"] else [],
    ))
    with httpx.Client(transport=transport) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        result = review_patch(first + second, model, lenses=("correctness",), scope="file")
    call = result["calls"][0]
    assert len(result["findings"]) == 5
    assert [call["patch_location_checks"][f["key"]] for f in call["findings"]] == [
        "changed_line", "context_line", "line_outside_hunks", "file_outside_patch", "no_line",
    ]


def test_patch_locations_handles_quoted_paths_and_header_like_added_lines():
    patch = (
        r'--- "a/\303\251.py"' "\n" r'+++ "b/\303\251.py"' "\n"
        "@@ -2,1 +2,1 @@\n-old\n+++ not-a-header.py\n"
        "@@ -6 +6 @@\n-old\n+new\n\\ No newline at end of file\n"
    )
    assert patch_locations(patch) == {"é.py": {2: "changed_line", 6: "changed_line"}}


def test_patch_locations_preserves_real_b_directory_in_git_no_prefix_patch():
    patch = "diff --git b/main.py b/main.py\n--- b/main.py\n+++ b/main.py\n@@ -1 +1 @@\n-a\n+b\n"
    assert patch_locations(patch) == {"b/main.py": {1: "changed_line"}}


def test_hunk_scope_keeps_line_numbers_and_header_for_each_unit():
    header = "diff --git a/demo.py b/demo.py\n--- a/demo.py\n+++ b/demo.py\n"
    first = "@@ -2 +2 @@\n-old='1'\n+new='1'\n"
    second = "@@ -90 +90 @@\n-old='2'\n+new='2'\n"
    patch = header + first + second
    context = 'Related "source"\n'
    limit = max(len(review_input(header + hunk, context)) for hunk in (first, second))
    assert hunk_units(patch, context, limit) == [header + first, header + second]
    seen = []

    def handle(request):
        user = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert user["related_source"] == context
        assert len(review_input(user["patch"], context)) <= limit
        line = 2 if "@@ -2 " in user["patch"] else 90
        seen.append(line)
        return reply([FINDING | {"line": line}])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        with pytest.raises(ValueError, match="call limit"):
            review_patch(patch, model, context=context, scope="hunk", max_input_chars=limit,
                         lenses=("edge-cases",), max_calls=1)
        assert seen == []
        with pytest.raises(ValueError, match="single hunk"):
            review_patch(patch, model, context=context, scope="hunk", max_input_chars=limit - 20,
                         lenses=("edge-cases",), max_calls=2)
        assert seen == []
        result = review_patch(patch, model, context=context, scope="hunk", max_input_chars=limit,
                              lenses=("edge-cases",), max_calls=2)
    assert sorted(seen) == [2, 90]
    assert [list(call["patch_location_checks"].values()) for call in result["calls"]] == [
        ["changed_line"], ["changed_line"],
    ]


def test_hunk_plan_preserves_a_mode_only_section():
    mode_change = "diff --git a/tool b/tool\nold mode 100644\nnew mode 100755\n"
    limit = len(review_input(PATCH, ""))
    assert hunk_units(PATCH + mode_change, "", limit) == [PATCH, mode_change]


def test_review_cli_combines_independent_checks_in_one_model_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MARSHAL_API_KEY", "test-key")
    monkeypatch.setenv("MARSHAL_MODEL", "test-model")
    monkeypatch.setenv("MARSHAL_API_BASE_URL", "https://review.example/v1")
    monkeypatch.setattr("sys.stdin", StringIO(PATCH))
    requests = []

    def respond(url, **kwargs):
        requests.append(kwargs["json"])
        assert json.loads(kwargs["json"]["messages"][1]["content"]) == {"patch": PATCH, "related_source": ""}
        response = reply([])
        response.request = httpx.Request("POST", url)
        return response

    monkeypatch.setattr(httpx, "post", respond)
    first = junit_check_evidence(
        PATCH, b'<testsuite><testcase name="repeat"/></testsuite>',
        b'<testsuite><testcase name="repeat"><failure message="wrong count"/></testcase></testsuite>',
        base_revision="base", head_revision="head", definition_sha256="a" * 64,
    )
    retained = first.checks[0].model_copy(update={
        "id": "existing", "base": first.checks[0].base.model_copy(update={"status": "fail"}),
    })
    second = first.model_copy(update={"checks": [first.checks[0], retained]})
    paths = [tmp_path / "a.json", tmp_path / "b.json"]
    for path, report in zip(paths, (first, second)):
        path.write_text(report.model_dump_json())

    assert cli.main(["review-api", "-", "--lens", "correctness", "--checks", str(paths[0]),
                     "--checks", str(paths[1])]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(requests) == 1
    assert report["checks"]["regressions"] == [first.checks[0].id]
    assert report["checks"]["persistent_failures"] == ["existing"]
    assert len(report["checks"]["comparisons"]) == 2


@pytest.mark.parametrize("fault, reason", [
    ("patch", "different patch"),
    ("revision", "same distinct base and head revisions"),
    ("same-revision", "same distinct base and head revisions"),
    ("id", "conflicting combined check ID"),
])
def test_invalid_combined_evidence_is_rejected_before_model_calls(fault, reason):
    evidence = junit_check_evidence(
        PATCH, b'<testsuite><testcase name="test"/></testsuite>', b'<testsuite><testcase name="test"/></testsuite>',
        base_revision="base", head_revision="head", definition_sha256="a" * 64,
    )
    invalid = evidence.model_copy(deep=True)
    if fault == "patch":
        invalid.patch_sha256 = "b" * 64
    elif fault in ("revision", "same-revision"):
        invalid.checks[0].head.revision = "base" if fault == "same-revision" else "other"
    else:
        invalid.checks[0].head.status = "fail"

    class UnexpectedModel:
        def complete(self, *args):
            raise AssertionError("invalid evidence must not reach the model")

    with pytest.raises(ValueError, match=reason):
        review_patch(PATCH, UnexpectedModel(), checks=[evidence, invalid])


@pytest.mark.parametrize("envelope", ['{"findings": [', "["])
def test_length_limited_reviews_keep_complete_findings_and_the_partial_status(envelope):
    complete = {**FINDING, "effect": "A literal ] or } inside a finding is data"}
    blocked_path = {**FINDING, "file": "../outside.py"}
    raw = envelope + json.dumps(complete) + "," + json.dumps(blocked_path) + ',{"title":"unfinished'

    def handle(_request):
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "length", "message": {"content": raw}}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 300},
        })

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        reviewed = review_patch(PATCH, model, lenses=("edge-cases",), trace_edge_cases=True)
    call, = reviewed["calls"]
    assert call["status"] == reviewed["status"] == "degraded"
    assert call["partial_response"] and "(length)" in call["error"]
    assert call["usage"]["completion_tokens"] == 300
    assert call["rejected_findings"] == 1
    assert call["behavior_trace"] == {"status": "unavailable", "entries": []}
    assert [f["effect"] for f in reviewed["findings"]] == [complete["effect"]]


@pytest.mark.parametrize("reason", ["stop", "content_filter", "tool_calls"])
def test_other_finish_reasons_do_not_salvage_invalid_json(reason):
    raw = '{"findings":[' + json.dumps(FINDING) + ',{"title":"unfinished'
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
        "choices": [{"finish_reason": reason, "message": {"content": raw}}],
    }))) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        reviewed = review_patch(PATCH, model, lenses=("correctness",))
    assert reviewed["status"] == "degraded"
    assert reviewed["findings"] == []
    assert "partial_response" not in reviewed["calls"][0]


@pytest.mark.parametrize("prefix, suffix, status", [
    ("```json\n", "\n```", "complete"),
    ("```JSON\r\n", "\r\n```", "complete"),
    ("```\n", "\n```", "complete"),
    ("```json\n", "", "degraded"),
    ("Intro\n```json\n", "\n```", "degraded"),
    ("```json\n", "\n```\nfollow-up text", "degraded"),
])
def test_review_patch_accepts_one_complete_json_fence(prefix, suffix, status):
    class Model:
        name = "mock"

        def complete(self, system, user, max_tokens):
            return prefix + json.dumps({"findings": [FINDING]}) + suffix, {}

    report = review_patch(PATCH, Model(), lenses=("correctness",))
    assert report["status"] == status
    assert [finding["title"] for finding in report["findings"]] == (
        [FINDING["title"]] if status == "complete" else []
    )


@pytest.mark.parametrize(
    "body, expected_count",
    [
        ('{"findings":[' + json.dumps(FINDING), 1),
        ('{"findings":[' + json.dumps(FINDING) + ' bad-token', 0),
        ('{"findings":[{"title":"unfinished', 0),
        (json.dumps({"findings": [FINDING]}), 1),
    ],
)
def test_length_limited_review_checks_json_item_boundaries(body, expected_count):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
        "choices": [{"finish_reason": "length", "message": {"content": body}}],
    }))) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key", client=client)
        reviewed = review_patch(PATCH, model, lenses=("correctness",))
    assert reviewed["status"] == "degraded"
    assert reviewed["calls"][0]["partial_response"]
    assert len(reviewed["findings"]) == expected_count
