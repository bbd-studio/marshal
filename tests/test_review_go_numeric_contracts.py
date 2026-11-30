from hashlib import sha256
import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_go_numeric_contracts import go_numeric_observations


SOURCE = """package sample

import "fmt"

func decode(data interface{}, dst Decoder) error {
    var text string
    switch value := data.(type) {
    case float64:
        text = fmt.Sprintf("%f", value)
    default:
        return nil
    }
    return dst.UnmarshalText([]byte(text))
}
"""


@pytest.mark.parametrize("transform", [
    lambda text: text.replace('"%f"', '"%g"'),
    lambda text: text.replace("return dst.UnmarshalText([]byte(text))", "fmt.Print(text)"),
    lambda text: text.replace("[]byte(text)", "[]byte(another)"),
    lambda text: text.replace("    return dst.", '    text = ""\n    return dst.'),
    lambda text: text.replace("dst Decoder)", "dst Decoder, fmt Formatter)"),
    lambda text: text.replace('import "fmt"', 'import fmt "example.invalid/format"'),
])
def test_go_numeric_context_skips_other_formatting_paths(transform):
    source = transform(SOURCE)
    paths = {"decode.go": {9:"changed_line"}}
    assert not go_numeric_observations(paths, lambda side, path: source.splitlines(keepends=True))


@pytest.mark.parametrize("grouped", [False, True])
def test_git_review_attaches_decimal_controls_to_forwarded_formatting(tmp_path, grouped):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = tmp_path / "decode.go"
    source.write_text(SOURCE.replace('"%f"', '"%g"'))
    docs = tmp_path / "guide.md"
    docs.write_text("ordinary document\n")
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text(SOURCE)
    docs.write_text("x" * 1470 + "\n")
    git("commit", "-qam", "head")

    class Recorder:
        name = "offline"

        def __init__(self):
            self.requests = []

        def complete(self, system, user, max_tokens):
            self.requests.append(user)
            return '{"findings":[]}', {}

    model = Recorder()
    budget = 1700 if grouped else 95000
    options = dict(max_calls=3, max_input_chars=budget, split_large_patch=grouped)
    report = review_git(tmp_path, "HEAD^", "HEAD", model, check_native_contracts=True, **options)
    assert report["status"] == "complete"
    tagged, = [json.loads(user) for user in model.requests if "Go numeric text measurements" in user]
    assert "0.0000000001" in tagged["related_source"]
    assert "0.000000" in tagged["related_source"]
    assert all(len(user) <= budget for user in model.requests)
    if grouped:
        unit, = report["go_numeric_units"]
        assert "a/guide.md" not in tagged["patch"]
        assert unit["context_sha256"] == sha256(tagged["related_source"].encode()).hexdigest()
        observation, = unit["observations"]
    else:
        observation, = report["investigation"]["go_numeric_observations"]
    assert observation["line"] == 9 and observation["callback_line"] == 13

    disabled = Recorder()
    review_git(tmp_path, "HEAD^", "HEAD", disabled, **options)
    assert all("Go numeric text measurements" not in user for user in disabled.requests)
