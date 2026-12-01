import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_python_exception_flow import python_exception_flow_observations


BASE = """\
def read_setting(loader, fallback):
    try:
        return loader.read()
    except LookupError:
        pass
    return fallback
"""
HEAD = BASE.replace("        pass", "        raise ValueError('missing setting')")


@pytest.mark.parametrize("grouped", [False, True])
def test_exception_flow_changed_handler_is_reported_to_git_review(tmp_path, grouped):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True, stdout=subprocess.DEVNULL)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    path = tmp_path / "settings.py"
    path.write_text(BASE)
    filler = [tmp_path / f"examples-{i}.txt" for i in range(2)] if grouped else []
    for file in filler:
        file.write_text("".join(f"example {row}: red\n" for row in range(20)))
    git("add", ".")
    git("commit", "-qm", "base")
    path.write_text(HEAD)
    for file in filler:
        file.write_text(file.read_text().replace("red", "blue"))
    git("commit", "-qam", "head")

    class Model:
        name = "mock"

        def complete(self, system, user, max_tokens):
            patch = json.loads(user)
            if "settings.py" in patch["patch"]:
                assert "Pinned Python exception-handler control-flow changes" in patch["related_source"]
                assert '"head_outcome":"raise"' in patch["related_source"]
            else:
                assert "exception-handler" not in patch["related_source"]
            return '{"findings":[]}', {}

    report = review_git(tmp_path, "HEAD^", "HEAD", Model(), max_calls=4 if grouped else 1,
                        max_input_chars=1100 if grouped else 95000,
                        split_large_patch=grouped, check_python_exception_flow=True)
    assert report["status"] == "complete"
    if grouped:
        assert report["investigation"]["mode"] == "full_patch_hunk_groups"
        [unit] = report["python_exception_flow_units"]
        facts = unit["observations"]
    else:
        facts = report["investigation"]["python_exception_flow_observations"]
    assert facts == [{
        "file": "settings.py", "function": "read_setting", "caught": "LookupError",
        "base_line": 4, "head_line": 4, "base_outcome": "fallthrough", "head_outcome": "raise",
        "base_terminal": "", "head_terminal": "raise ValueError('missing setting')",
        "protected_calls": ["loader.read()"],
    }]


def test_exception_flow_requires_matching_protected_code():
    def read(side, path):
        return (BASE if side == "base" else HEAD.replace("loader.read()", "loader.get()")).splitlines(keepends=True)

    assert python_exception_flow_observations({"settings.py": {5: "changed_line"}}, read) == []
