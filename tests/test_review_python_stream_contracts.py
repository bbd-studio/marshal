import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_python_stream_contracts import (
    python_stream_contract_guidance,
    python_stream_contract_observations,
)


BEFORE = """\
import io as streams

class Cursor:
    def __next__(self):
        return next(self.entries)

class Annotation(streams.TextIOWrapper):
    def __init__(self, handle):
        super().__init__(handle, encoding="utf-8")

def page(original):
    return original
"""
AFTER = BEFORE.replace(
    "        return next(self.entries)",
    "        try:\n            return next(self.entries)\n"
    "        except StopIteration:\n            raise ValueError('no entry')",
).replace("    return original", "    return Annotation(original.buffer)")


@pytest.mark.parametrize(("grouped", "limit"), [(False, 95000), (True, 1600)])
def test_git_review_exposes_measured_stream_contracts(tmp_path, grouped, limit):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True, stdout=subprocess.DEVNULL)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    code = tmp_path / "cursor.py"
    code.write_text(BEFORE)
    examples = [tmp_path / f"example-{n}.txt" for n in range(2)] if grouped else []
    for example in examples:
        example.write_text("".join(f"example {n}: red\n" for n in range(36)))
    git("add", ".")
    git("commit", "-qm", "base")
    code.write_text(AFTER)
    for example in examples:
        example.write_text(example.read_text().replace("red", "blue"))
    git("commit", "-qam", "head")

    class Recorder:
        name = "offline"

        def complete(self, system, user, max_tokens):
            if system.startswith("Investigate"):
                return '{"requests":[]}', {}
            data = json.loads(user)
            if "cursor.py" in data["patch"]:
                assert "Pinned Python stream and iterator patterns" in data["related_source"]
                assert "ordinary iteration" in data["related_source"]
                assert '"original_can_write":false' in data["related_source"]
                assert '"original_can_write":true' in data["related_source"]
            return '{"findings":[]}', {}

    report = review_git(tmp_path, "HEAD^", "HEAD", Recorder(), max_calls=4 if grouped else 1,
                        max_input_chars=limit, split_large_patch=grouped, check_native_contracts=True)
    if grouped:
        [unit] = report["python_stream_contract_units"]
        facts = unit["observations"]
    else:
        facts = report["investigation"]["python_stream_contract_observations"]
    assert {fact["kind"] for fact in facts} == {"iterator_exhaustion", "borrowed_buffer"}


def test_preserved_stop_iteration_and_explicit_detach_do_not_produce_claims():
    head = AFTER.replace("raise ValueError('no entry')", "raise StopIteration").replace(
        "    return Annotation(original.buffer)",
        "    temporary = Annotation(original.buffer)\n    return temporary.detach()",
    )

    def read(side, path):
        return (BEFORE if side == "base" else head).splitlines(keepends=True)

    facts = python_stream_contract_observations(
        {"cursor.py": dict.fromkeys(range(1, 30), "changed_line")}, read,
    )
    assert facts == []


def test_guidance_checks_ordinary_stream_errors_from_builtin_behavior():
    facts = [{"kind": "borrowed_buffer"}]
    assert '"close":{"buffer_closed":true,"original_can_write":false}' in python_stream_contract_guidance(facts)
