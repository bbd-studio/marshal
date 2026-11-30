from marshal_core.review_git_finding_examples import check_examples


def test_finding_examples_use_pinned_stub_without_importing_project():
    path = "src/example-stubs/__init__.pyi"
    text = """if True:
    class Feature(object):
        def __init__(self, value, required, enabled=True): ...
"""
    findings = [{"key": "abc", "file": "src/native.c", "trigger":
                 "`class C: obj = example.Feature(1)` or `example.Feature(1, 2)`."},
                {"key": "bcd", "file": "src/native.c", "trigger":
                 "`example.Feature(1, *arguments)` or `unknown.Example(1)`."}]

    def read(side, file):
        assert (side, file) == ("head", path)
        return text.splitlines(keepends=True)

    (problem,) = check_examples(findings, {path}, read)
    assert problem["finding"] == "abc" and problem["example"] == "example.Feature(1)"
    assert problem["status"] == "does_not_bind"
    assert problem["declarations"][0]["file"] == path
    assert "required" in problem["declarations"][0]["reason"]


def test_finding_example_that_matches_one_overload_is_not_flagged():
    path = "example.pyi"
    source = """from typing import overload
@overload
def parse(value: str, strict: bool) -> str: ...
@overload
def parse(value: bytes) -> str: ...
"""
    findings = [{"key":"aa", "file":"raw.c", "trigger":"Use `example.parse(b'value')`."}]
    assert check_examples(findings, {path}, lambda side, file: source.splitlines(keepends=True)) == []


def test_finding_example_follows_a_local_public_reexport():
    sources = {
        "src/example/__init__.py": "from .api import inner as parse\n",
        "src/example/api.py": "def inner(value, *, required):\n    return value\n",
    }
    findings = [{"key": "ab", "file": "src/example/api.py", "trigger": "Call `example.parse('sample')`."}]
    rows = check_examples(findings, set(sources), lambda side, file: sources[file].splitlines(keepends=True))
    assert rows[0]["declarations"][0]["file"] == "src/example/api.py"
    assert "required" in rows[0]["declarations"][0]["reason"]


def test_finding_example_checks_first_statement_forwarding_through_kwargs():
    path = "src/example/api.py"
    source = """class Parent:
    def __init__(self, value, *, enabled=True):
        pass

class Option(Parent):
    def __init__(self, value, **kwargs):
        super().__init__(value, **kwargs)
"""
    sources = {"src/example/__init__.py": "from .api import Option\n", path: source}
    findings = [{"key": "ab", "file": path,
                 "trigger": "Call `example.Option(1, missing=True)` or `example.Option(1, enabled=False)`."}]
    (row,) = check_examples(findings, set(sources), lambda side, file: sources[file].splitlines(keepends=True))
    assert row["declarations"][0]["line"] == 2
    assert "unexpected keyword argument 'missing'" in row["declarations"][0]["reason"]
    sources[path] = source.replace("        super().__init__", '        kwargs.pop("missing", None)\n        super().__init__')
    assert check_examples(findings, set(sources), lambda side, file: sources[file].splitlines(keepends=True)) == []
