import json
from io import StringIO

import httpx
import pytest

from marshal_core import cli
from marshal_core.review_api import ChatCompletionsModel, review_patch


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


def test_output_limit_keeps_token_usage():
    def handle(request):
        assert json.loads(request.content)["enable_thinking"] is False
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "length"}],
            "usage": {"completion_tokens": 8},
        })

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        model = ChatCompletionsModel("mock", "https://review.example/v1", "test-key",
                                     disable_thinking=True, client=client)
        result = review_patch(PATCH, model, lenses=("correctness",), max_output_tokens=8)
    assert result["status"] == "degraded"
    call, = result["calls"]
    assert call["usage"] == {"completion_tokens": 8}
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
