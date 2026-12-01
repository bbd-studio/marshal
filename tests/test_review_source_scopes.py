import json
import subprocess

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_source_scopes import callable_source_spans, enclosing_callable


@pytest.mark.parametrize(("enabled", "size", "expect_function"), [(True, 38, True), (False, 38, False),
                                                                  (True, 170, False)])
def test_investigation_reads_complete_pinned_callable_when_it_fits(tmp_path, enabled, size, expect_function):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True, stdout=subprocess.DEVNULL)

    git("init", "-q")
    git("config", "user.name", "Tester")
    git("config", "user.email", "tester@example.invalid")
    source = tmp_path / "pipeline.py"
    code = "def configure_boundary(value):\n    options = []\n" + "".join(
        f"    options.append({index})\n" for index in range(size))
    source.write_text(code + "    return options[0]\n")
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text(code + "    return options[-1]\n")
    git("commit", "-qam", "head")

    class Recorder:
        name = "fixture"

        def complete(self, system, user, max_tokens):
            if system.startswith("Investigate"):
                return json.dumps({"requests": [{
                    "kind": "read", "side": "head", "path": "pipeline.py", "line": size + 3,
                    "extent": "function",
                }]}), {}
            context = json.loads(user)["related_source"]
            assert ("def configure_boundary(value):" in context) == expect_function
            assert "return options[-1]" in context
            return '{"findings":[]}', {}

    report = review_git(tmp_path, "HEAD^", "HEAD", Recorder(), max_calls=2,
                        function_source=enabled)
    answer, = report["investigation"]["lookups"]
    assert (answer.get("extent") == "function") == expect_function
    assert report["status"] == "complete"


def test_typescript_arrow_scope_retains_binding_name_and_body():
    pytest.importorskip("tree_sitter_typescript")
    code = "const outer = (size: number) => {\n  const cap = size + 1;\n  return cap;\n};\n"
    assert enclosing_callable(callable_source_spans("options.cts", code), 3) == (1, 4)


def test_python_lookup_prefers_nearest_callable_with_decorator():
    code = "def outer():\n    @decorator\n    def inner():\n        return 1\n    return inner()\n"
    assert enclosing_callable(callable_source_spans("options.py", code), 4) == (2, 4)


def test_python_local_caller_spans_retain_actual_guarded_call_sites():
    from marshal_core.review_source_scopes import python_local_caller_spans

    text = """\
class Processor:
    def deliver(self):
        return None

    def run(self, ready):
        if not ready:
            return
        self.deliver()

def setup(handler):
    return handler.deliver()
"""
    assert python_local_caller_spans(text, 3, "") == [("deliver", 8), ("deliver", 11)]
    assert python_local_caller_spans(text, 3, "", max_callers=1) == [("deliver", 8)]


def test_python_local_caller_spans_skip_ambiguous_method_definitions():
    from marshal_core.review_source_scopes import python_local_caller_spans

    text = """\
class First:
    def stop(self):
        pass

class Second:
    def stop(self):
        pass

def run(value):
    value.stop()
"""
    assert python_local_caller_spans(text, 3, "stop was called") == []


def test_git_investigation_routes_actual_callers_into_review_context(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True, stdout=subprocess.DEVNULL)

    git("init", "-q")
    git("config", "user.name", "Tester")
    git("config", "user.email", "tester@example.invalid")
    source = tmp_path / "controller.py"
    before = """\
class Processor:
    def deliver(self):
        return "ready"

    def run(self, allowed):
        if not allowed:
            return "blocked"
        return self.deliver()
"""
    source.write_text(before)
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text(before.replace('"ready"', '"sent"'))
    git("commit", "-qam", "head")

    class Recorder:
        name = "fixture"

        def complete(self, system, user, max_tokens):
            if system.startswith("Investigate"):
                assert '"extent":"callers"' in system
                return json.dumps({"requests": [{
                    "kind": "read", "side": "head", "path": "controller.py", "line": 3, "extent": "callers",
                }]}), {}
            assert "if not allowed:" in json.loads(user)["related_source"]
            return '{"findings":[]}', {}

    report = review_git(tmp_path, "HEAD^", "HEAD", Recorder(), max_calls=2, function_source=True)
    [answer] = report["investigation"]["lookups"]
    assert answer["extent"] == "callers"
    [caller] = answer["callers"]
    assert caller["callee"] == "deliver" and caller["line"] == 8
    assert caller["start_line"] == 5 and "return self.deliver()" in caller["text"]
