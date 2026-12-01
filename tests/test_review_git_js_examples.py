import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_git_js_examples import observe_js_examples, observe_js_numeric_examples


FINDING = {
    "key": "sample",
    "file": "src/schema.ts",
    "line": 1,
    "title": "Transformation output is discarded",
    "severity": "mid",
    "trigger": "Use a schema such as z.string().default('').transform((value) => value.split(',')).optional().",
    "effect": "The optional wrapper drops the transformed value.",
    "evidence": "The callback receives the literal default.",
    "fix": "Preserve the successful result.",
}


def test_javascript_observations_distinguish_literal_operations_from_callbacks():
    finding = FINDING | {"effect": "Compare `''.split('')` with `'a,b,'.split(',')`."}
    callback, empty, trailing = observe_js_examples([finding])
    assert callback["scope"] == "callback_with_literal_input" and callback["output"] == [""]
    assert empty["scope"] == "literal_operation" and empty["output"] == []
    assert trailing["output"] == ["a", "b", ""]


@pytest.mark.parametrize("trigger", [
    "`value.split(',')`",
    "`'a,b'.split(/,/)`",
    "`'a,b'.split(',', 1)`",
    "`'日本'.split('')`",
    r"`'a\nb'.split('\n')`",
    "z.string().default(getDefault()).transform(value => value.split(','))",
    "z.string().default('').transform(value => other.split(','))",
    "z.string().default('').transform(value => value ? value.split(',') : [])",
    "z.string().default('').transform(async value => value.split(','))",
])
def test_javascript_observations_skip_unverified_expressions(trigger):
    assert observe_js_examples([FINDING | {"trigger": trigger}]) == []


def test_javascript_numeric_observations_compare_literal_expectations():
    finding = FINDING | {"evidence": "Compare `Math.floor((2 - 6) * -3) === -12` and `1e+03 / 4`."}
    assert observe_js_numeric_examples([finding]) == [
        {"finding": "sample", "example": "Math.floor((2 - 6) * -3) === -12",
         "output": 12.0, "expected": -12.0, "equal": False},
        {"finding": "sample", "example": "1e+03 / 4", "output": 250.0},
    ]


@pytest.mark.parametrize("statement", [
    "Math.floor(fetch(1))", "Math.random()", "x * 3", "1 / 0", "0x1 * 4", "00 + 1",
    "3 + 4 # comment", "Number(2)", "3 ** 1000", "--3 + 2", "1++2",
])
def test_javascript_numeric_observations_require_closed_finite_arithmetic(statement):
    finding = FINDING | {"evidence": f"`{statement}`"}
    assert observe_js_numeric_examples([finding]) == []


@pytest.mark.parametrize("group", [False, True])
def test_git_review_reports_literal_measurement_without_rewriting_finding(tmp_path, group):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = tmp_path / "src" / "schema.ts"
    source.parent.mkdir()
    source.write_text("export const schema = 0;\n")
    docs = tmp_path / "docs.md"
    docs.write_text("original\n")
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text("export const schema = 1;\n")
    docs.write_text("x" * 700 + "\n")
    git("commit", "-qam", "head")

    class Recorder:
        name = "offline"

        def complete(self, system, user, max_tokens):
            findings = [FINDING | {"evidence": "`Math.floor(3.7) === 4`."}] if (
                "a/src/schema.ts" in json.loads(user)["patch"]) else []
            return json.dumps({"findings": findings}), {}

    settings = dict(max_calls=3, split_large_patch=group, max_input_chars=1000 if group else 10000)
    before = review_git(tmp_path, "HEAD^", "HEAD", Recorder(), **settings)
    after = review_git(tmp_path, "HEAD^", "HEAD", Recorder(), check_finding_examples=True, **settings)
    assert before["findings"] == after["findings"]
    assert "literal_example_observations" not in before
    row, = after["literal_example_observations"]
    assert row["finding"] == after["findings"][0]["key"]
    assert row["output"] == [""]
    [numeric] = after["numeric_example_observations"]
    assert numeric["finding"] == after["findings"][0]["key"]
    assert numeric["equal"] is False and numeric["output"] == 3.0
    assert after["example_validation"] == []
