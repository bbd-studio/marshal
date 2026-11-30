from hashlib import sha256
import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_yaml_contracts import yaml_literal_observations


SOURCE = r'''fn emit(writer: &mut String, text: &str) {
    writeln!(writer, " |-")?;
    for line in text.split('\n') {
        writeln!(writer, "{}", line)?;
    }
}
'''


@pytest.mark.parametrize("source", (
    SOURCE.replace('" |-"', '" |2-"'),
    SOURCE.replace('writeln!(writer, "{}"', 'writeln!(other, "{}"'),
    SOURCE.replace(r".split('\n')", ".lines()"),
    SOURCE.replace('    writeln!(writer, " |-")?', '    // writeln!(writer, " |-")?'),
))
def test_yaml_contracts_ignore_other_writes(source):
    index = {"emit.rs": {2: "changed_line"}}
    assert yaml_literal_observations(index, lambda side, path: source.splitlines(keepends=True)) == []


@pytest.mark.parametrize("grouped", [False, True])
def test_git_review_attaches_yaml_examples_only_to_the_matching_patch(tmp_path, grouped):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = tmp_path / "emit.rs"
    source.write_text(SOURCE.replace('" |-"', '" |2-"'))
    docs = tmp_path / "usage.md"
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

    budget = 1700 if grouped else 95000
    model = Recorder()
    options = dict(max_calls=3, max_input_chars=budget, split_large_patch=grouped)
    report = review_git(tmp_path, "HEAD^", "HEAD", model, check_native_contracts=True, **options)
    assert report["status"] == "complete"
    tagged, = [json.loads(user) for user in model.requests if "YAML literal block indentation" in user]
    assert "ParserError" in tagged["related_source"] and "note: |2-" in tagged["related_source"]
    assert all(len(user) <= budget for user in model.requests)
    if grouped:
        row, = report["yaml_literal_units"]
        assert "a/emit.rs" in tagged["patch"] and "a/usage.md" not in tagged["patch"]
        assert row["context_sha256"] == sha256(tagged["related_source"].encode()).hexdigest()
    else:
        row, = report["investigation"]["yaml_literal_observations"]
        assert row["line"] == 2 and row["path"] == "emit.rs"

    disabled = Recorder()
    review_git(tmp_path, "HEAD^", "HEAD", disabled, **options)
    assert all("YAML literal block indentation" not in user for user in disabled.requests)
