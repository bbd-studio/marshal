from hashlib import sha256
import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_markdown_contracts import markdown_fence_observations, markdown_label_locations
from marshal_core.review_patch_units import review_input


SOURCE = """function Example({body, hint}) {
  const markdown = hint ? `${body} :hint[${hint}]` : body
  return (
    <NoteMarkdown source={markdown} />
  )
}
"""


@pytest.mark.parametrize("source", [
    SOURCE.replace("} :hint", r"}\n :hint"),
    SOURCE.replace("source={markdown}", "source={body}"),
    SOURCE.replace("NoteMarkdown", "PlainText"),
    SOURCE.replace(":hint[${hint}]", "debug"),
])
def test_fence_context_skips_non_matching_source_writers(source):
    locations = {"component.tsx": {2:"changed_line"}}
    assert not markdown_fence_observations(locations, lambda side,path:source.splitlines(keepends=True))


def test_empty_directive_marker_does_not_receive_label_measurements():
    source = SOURCE.replace("$" + "{hint}", "")
    observations = markdown_fence_observations(
        {"component.tsx": {2: "changed_line"}}, lambda side, path: source.splitlines(keepends=True),
    )
    assert len(observations) == 1
    assert markdown_label_locations(observations) == []


@pytest.mark.parametrize("grouped", [False, True])
def test_git_review_attaches_fence_context_to_the_markdown_writer(tmp_path, grouped):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = tmp_path / "component.tsx"
    source.write_text(SOURCE.replace("} :hint", r"}\n :hint"))
    docs = tmp_path / "guide.md"
    docs.write_text("plain guide\n")
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text(SOURCE)
    docs.write_text("x" * 2170 + "\n")
    git("commit", "-qam", "head")

    class Recorder:
        name = "offline"

        def __init__(self):
            self.requests = []

        def complete(self, system, user, max_tokens):
            self.requests.append(user)
            return '{"findings":[]}', {}

    model = Recorder()
    budget = 2400 if grouped else 95000
    options = dict(max_calls=3, max_input_chars=budget, split_large_patch=grouped)
    result = review_git(tmp_path, "HEAD^", "HEAD", model, check_native_contracts=True, **options)
    assert result["status"] == "complete"
    tagged, = [json.loads(user) for user in model.requests if "Markdown fence measurements" in user]
    assert "react-markdown 10.1.0" in tagged["related_source"]
    assert "marker</p>" in tagged["related_source"]
    assert "text-directive label measurements" in tagged["related_source"]
    assert all(len(user) <= budget for user in model.requests)
    if grouped:
        unit, = result["markdown_fence_units"]
        label_unit, = result["markdown_label_units"]
        assert "a/guide.md" not in tagged["patch"]
        assert unit["context_sha256"] == sha256(tagged["related_source"].encode()).hexdigest()
        assert label_unit["context_sha256"] == unit["context_sha256"]
        finding, = unit["observations"]
    else:
        finding, = result["investigation"]["markdown_fence_observations"]
        assert result["investigation"]["markdown_label_observations"] == [finding]
    assert finding["line"] == 2 and finding["consumer"] == "NoteMarkdown"

    disabled = Recorder()
    review_git(tmp_path, "HEAD^", "HEAD", disabled, **options)
    assert all("Markdown fence measurements" not in user for user in disabled.requests)

    if not grouped:
        patch = json.loads(disabled.requests[0])["patch"]
        fence = tagged["related_source"].split("\n\nMarkdown text-directive label measurements", 1)[0]
        limit = len(review_input(patch, "")) + 3 * len(fence) + 30
        tight = Recorder()
        result = review_git(tmp_path, "HEAD^", "HEAD", tight, max_calls=1,
                            max_input_chars=limit, check_native_contracts=True)
        assert result["investigation"]["markdown_fence_observations"] == [finding]
        assert "markdown_label_observations" not in result["investigation"]
        assert "text-directive label measurements" not in tight.requests[0]
