import ast
import json
from pathlib import Path
import subprocess

from marshal_core.review_git import review_git
from marshal_core.review_git_stdlib import stdlib_observations


def test_stdlib_observations_measure_changed_stream_type_guards():
    source = """import http.client
from io import BytesIO as ByteStream
def read(stream):
    if isinstance(stream, http.client.HTTPResponse):
        return stream.read()
    if isinstance(stream, ByteStream):
        return stream.read()
"""
    changed = {"reader.py": {4: "changed_line", 6: "changed_line"}}

    def read(_side, _path):
        return source.splitlines(keepends=True)

    assert stdlib_observations(changed, {"reader.py"}, read) == []
    rows = stdlib_observations(changed, {"reader.py"}, read, include_call_context=True)
    assert [(row["api"], row["selection"]) for row in rows] == [
        ("http.client.HTTPResponse", "type_guard"), ("io.BytesIO", "type_guard"),
    ]
    assert ast.literal_eval(rows[0]["observations"][0]["returned"])["fp_released"] is True
    open_eof, closed_eof = [ast.literal_eval(case["returned"]) for case in rows[1]["observations"]]
    assert (open_eof["closed"], open_eof["second"]) == (False, "b''")
    assert (closed_eof["closed"], closed_eof["second"]) == (True, "ValueError")

    source = source.replace("def read(stream):", "def read(stream, isinstance):")
    assert stdlib_observations(changed, {"reader.py"}, read, include_call_context=True) == []


def test_stdlib_observations_use_only_fixed_calls_and_certain_bindings():
    source = """
from decimal import Decimal as D
import math as m
from datetime import datetime as DT

def amount(source):
    return D.from_float(source.read())

def ignored(D):
    return D.from_float(1)

def finite(value):
    return m.isfinite(value)

def unchanged(value):
    return DT.fromisoformat(value)
"""
    index = {"example.py": {7: "changed_line", 10: "changed_line", 13: "changed_line"}}

    def read(side, path):
        assert (side, path) == ("head", "example.py")
        return source.splitlines(keepends=True)

    observed = stdlib_observations(index, {"example.py"}, read)
    assert [row["api"] for row in observed] == ["decimal.Decimal.from_float", "math.isfinite"]
    assert observed[0]["observations"][0] == {
        "argument": "1", "type": "Decimal", "returned": "Decimal('1')", "equals_integer_argument": True,
    }
    large = observed[0]["observations"][2]
    assert large["argument"] == "10**400" and large["equals_integer_argument"] is True
    assert large["representation_truncated"] is True
    assert observed[0]["observations"][-1] == {"argument": '"1"', "raised": "TypeError"}
    assert [row["api"] for row in stdlib_observations(index, {"example.py", "decimal.py"}, read)] == ["math.isfinite"]


def test_defaultdict_reports_the_factory_argument_contract():
    source = ["from collections import defaultdict as mapping\n", "result = mapping(data)\n"]
    index = {"reader.py": {2: "changed_line"}}

    def read(_side, _path):
        return source

    observed, = stdlib_observations(index, {"reader.py"}, read)
    assert observed["api"] == "collections.defaultdict"
    rejected, accepted = observed["observations"]
    assert rejected["raised"] == "TypeError"
    assert accepted["type"] == "defaultdict"
    assert "'seen': 3" in accepted["returned"]
    assert not stdlib_observations(index, {"reader.py", "collections.py"}, read)


def test_text_wrapper_ownership_observed_at_super_constructor():
    source = [
        "from io import TextIOWrapper as Wrapper\n",
        "class Text(Wrapper):\n",
        "    def __init__(self, stream):\n",
        "        super().__init__(stream)\n",
    ]
    (observed,) = stdlib_observations(
        {"screen.py": {4: "changed_line"}}, {"screen.py"}, lambda side, file: source,
    )
    assert observed["api"] == "io.TextIOWrapper" and observed["line"] == 4
    closed, finalized, detached = observed["observations"]
    assert closed["returned"] == "{'buffer_closed': True, 'original_can_write': False}"
    assert finalized["returned"] == closed["returned"]
    assert detached["returned"] == "{'buffer_closed': False, 'original_can_write': True}"


def test_reviewer_receives_stdlib_observation_without_a_new_model_call(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = Path(tmp_path, "sample.py")
    source.write_text("from decimal import Decimal\ndef compute(value):\n    return value\n")
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text(source.read_text().replace("return value", "return Decimal.from_float(value)"))
    git("commit", "-qam", "head")

    class Model:
        name = "offline"
        calls = 0

        def complete(self, system, user, max_tokens):
            self.calls += 1
            context = json.loads(user)["related_source"]
            assert "decimal.Decimal.from_float" in context
            assert "Decimal('1')" in context
            return '{"requests":[]}' if system.startswith("Investigate") else '{"findings":[]}', {}

    model = Model()
    result = review_git(tmp_path, "HEAD^", "HEAD", model, max_calls=2, check_stdlib=True)
    assert result["status"] == "complete" and model.calls == 2
    assert result["investigation"]["stdlib_observations"][0]["line"] == 3


def test_stdlib_observations_distinguish_runtime_versions(monkeypatch):
    import marshal_core.review_git_stdlib as stdlib

    source = ["from datetime import datetime\n", 'x = datetime.fromisoformat("2024-01-02")\n']
    seen = []

    def optional(interpreter, apis):
        seen.append(interpreter)
        assert apis == ["datetime.datetime.fromisoformat"]
        return {"runtime": "CPython 3.10", "results": {
            apis[0]: [{"argument": 'short fractional ISO time', "raised": "ValueError"}],
        }}

    monkeypatch.setattr(stdlib, "_other_runtime", optional)
    configured = Path("/optional/trusted/python")
    runs = stdlib_observations({"sample.py": {2: "changed_line"}}, {"sample.py"},
                               lambda side, file: source, (configured,))
    assert seen == [configured]
    assert runs[0]["runtime"] != runs[1]["runtime"]
    assert runs[1]["observations"][0]["raised"] == "ValueError"


def test_stdlib_observations_include_unchanged_call_and_actual_handlers():
    source = [
        "import datetime as dt\n",
        "def parse(value):\n",
        "    seconds = float(value)\n",
        "    try:\n",
        "        return dt.timedelta(seconds=seconds)\n",
        "    except OverflowError:\n",
        "        return None\n",
        "def unrelated(value):\n",
        "    return dt.datetime.fromisoformat(value)\n",
    ]
    patch = {"scope.py": {3: "changed_line"}}

    def read(side, file):
        assert (side, file) == ("head", "scope.py")
        return source

    assert stdlib_observations(patch, {"scope.py"}, read) == []
    (result,) = stdlib_observations(patch, {"scope.py"}, read, include_call_context=True)
    assert result["api"] == "datetime.timedelta" and result["function"] == "parse"
    assert result["call_changed"] is False
    assert result["local_handlers"] == ["OverflowError"]
    assert result["observations"][1] == {"argument": "seconds=float('nan')", "raised": "ValueError"}
