import json
import subprocess

from marshal_core.review_git import review_git
from marshal_core.review_pandas_fwf import pandas_fwf_observations


READERS = "pandas/io/parsers/readers.py"
BASE = "pandas/io/parsers/base_parser.py"
PYTHON = "pandas/io/parsers/python_parser.py"
SOURCE = {
    READERS: '''
from pandas.io.parsers.python_parser import FixedWidthFieldParser, PythonParser

def read_fwf(filepath_or_buffer, colspecs="infer", widths=None, infer_nrows=100, **kwds):
    if colspecs is None and widths is None:
        raise ValueError("Must specify either colspecs or widths")
    elif colspecs not in (None, "infer") and widths is not None:
        raise ValueError("You must specify only one of 'widths' and 'colspecs'")
    if widths is not None:
        colspecs, col = [], 0
        for w in widths:
            colspecs.append((col, col + w))
            col += w
    kwds["colspecs"] = colspecs
    kwds["infer_nrows"] = infer_nrows
    kwds["engine"] = "python-fwf"
    return _read(filepath_or_buffer, kwds)

def _read(filepath_or_buffer, kwds):
    parser = TextFileReader(filepath_or_buffer, **kwds)
    return parser.read()

class TextFileReader:
    def __init__(self, f, engine, **options):
        self.options, self.engine = self._clean_options(options, engine)
        self._engine = self._make_engine(f, self.engine)
    def _make_engine(self, f, engine):
        mapping = {"python-fwf": FixedWidthFieldParser}
        return mapping[engine](f, **self.options)
''',
    BASE: """
class ParserBase:
    def __init__(self, kwds):
        self.usecols, self.usecols_dtype = self._validate_usecols_arg(kwds["usecols"])
    def _validate_usecols_arg(self, usecols):
        usecols_dtype = lib.infer_dtype(usecols, skipna=False)
        if usecols_dtype not in ("empty", "integer", "string"):
            raise ValueError("invalid usecols")
        return set(usecols), usecols_dtype
""",
    PYTHON: """
class PythonParser(ParserBase):
    def __init__(self, f, **kwds):
        super().__init__(kwds)
    def _infer_columns(self):
        if self.usecols is None or len(names) >= num_original_columns:
            columns = self._handle_usecols([names], names, num_original_columns)
        else:
            if not callable(self.usecols) and len(names) != len(self.usecols):
                raise ValueError("names do not match selected fields")
            self._handle_usecols([names], names, ncols)
            columns = [names]
            num_original_columns = ncols
        return columns
    def _handle_usecols(self, columns, names, ncols):
        col_indices = self.usecols

class FixedWidthFieldParser(PythonParser):
    def __init__(self, f, **kwds):
        self.colspecs = kwds.pop("colspecs")
        self.infer_nrows = kwds.pop("infer_nrows")
        PythonParser.__init__(self, f, **kwds)
""",
}
GUARD = """
    names = kwds.get("names")
    if names is not None:
        if len(names) != len(colspecs):
            raise ValueError("Length of colspecs must match length of names")

"""
ANCHOR = '    kwds["colspecs"]'
BAD = SOURCE[READERS].replace(ANCHOR, GUARD + ANCHOR)
FIXED = BAD.replace("if len(names) != len(colspecs):", 'if kwds.get("usecols") is None and len(names) != len(colspecs):')
INFERRING_CONSUMER = SOURCE[PYTHON].replace("super().__init__(kwds)", "super().__init__(kwds)\n        self._make_reader(f)") + """
    def _make_reader(self, f):
        self.data = FixedWidthReader(f, self.colspecs, self.delimiter, self.comment, self.skiprows, self.infer_nrows)

class FixedWidthReader:
    def __init__(self, f, colspecs, delimiter, comment, skiprows=None, infer_nrows=100):
        if colspecs == "infer":
            self.colspecs = self.detect_colspecs(infer_nrows=infer_nrows, skiprows=skiprows)
        else:
            self.colspecs = colspecs

    def detect_colspecs(self, infer_nrows=100, skiprows=None):
        rows = self.get_rows(infer_nrows, skiprows)
        edges = self.detect_edges(rows)
        edge_pairs = list(zip(edges[::2], edges[1::2]))
        return edge_pairs
"""


def test_fwf_only_reports_a_projection_change_with_the_same_confirmed_dispatch():
    before, head = SOURCE.copy(), {**SOURCE, READERS: BAD}

    def read(side, path):
        return (before if side == "base" else head).get(path, "").splitlines(keepends=True)

    line = next(i for i, statement in enumerate(BAD.splitlines(), 1) if "if len(names)" in statement)
    location = {READERS: {line: "changed_line"}}
    [issue] = pandas_fwf_observations(location, read)
    assert issue["line"] == line and issue["input"]["usecols"] == [0, 2]
    assert not issue["after"]["entered_parser"]
    assert issue["before"]["columns"] == ["a", "c"]

    head[PYTHON] = SOURCE[PYTHON].replace('kwds.pop("infer_nrows")', 'kwds.pop("usecols")')
    assert not pandas_fwf_observations(location, read)
    head.update({PYTHON: SOURCE[PYTHON], READERS: FIXED})
    assert not pandas_fwf_observations(location, read)
    before[READERS] = BAD
    [repair] = pandas_fwf_observations(location, read)
    assert not repair["rejects_projection"] and repair["after"] == issue["before"]


def test_fwf_projection_evidence_stays_with_the_changed_reader_hunk(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True).strip()

    def store(path, body):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(body)

    def snapshot():
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "snapshot")
        return git("rev-parse", "HEAD")

    class Capture:
        name = "offline"

        def __init__(self):
            self.requests = []

        def complete(self, system, user, max_tokens):
            self.requests.append(json.loads(user))
            return '{"findings":[]}', {}

    git("init", "-q")
    for path, body in SOURCE.items():
        store(path, body)
    base = snapshot()
    store(READERS, BAD)
    for name in ("first", "second"):
        store(f"docs/{name}.md", "p" * 2200)
    affected = snapshot()
    model = Capture()
    report = review_git(tmp_path, base, affected, model, max_calls=3, max_input_chars=3200,
                        split_large_patch=True, check_native_contracts=True)
    assert len(model.requests) == 3
    [unit] = report["pandas_fwf_units"]
    [request] = [request for request in model.requests if "Pinned read_fwf" in request["related_source"]]
    assert READERS in request["patch"] and unit["observations"][0]["path"] == READERS

    store(READERS, FIXED)
    fixed = snapshot()
    model = Capture()
    repaired = review_git(tmp_path, affected, fixed, model, max_calls=1, check_native_contracts=True)
    assert repaired["pandas_fwf_repairs"][0]["after"]["columns"] == ["a", "c"]
    assert "Pinned read_fwf" not in model.requests[0]["related_source"]


def test_fwf_inference_and_projection_transitions_are_independent():
    before = {**SOURCE, PYTHON: INFERRING_CONSUMER}
    head = {**before, READERS: BAD}
    line = next(i for i, statement in enumerate(BAD.splitlines(), 1) if "if len(names)" in statement)

    def read(side, path):
        return (before if side == "base" else head).get(path, "").splitlines(keepends=True)

    location = {READERS: {line: "changed_line"}}
    projected, inferred = pandas_fwf_observations(location, read)
    assert projected["rejects_projection"]
    assert inferred["rejects_inference"] and inferred["sentinel_length"] == 5
    assert inferred["input"]["names"] == ["a", "b", "c"]
    assert "widths" not in inferred["input"] and "usecols" not in inferred["input"]
    assert not inferred["after"]["entered_parser"]

    # Fixing the projection gate alone can still reject the default inference call.
    before[READERS], head[READERS] = BAD, FIXED
    [projection_fix] = pandas_fwf_observations(location, read)
    assert not projection_fix["rejects_projection"]

    before[READERS] = FIXED
    head[READERS] = FIXED.replace("and len(names)", 'and colspecs != "infer" and len(names)')
    [inference_fix] = pandas_fwf_observations(location, read)
    assert not inference_fix["rejects_inference"] and inference_fix["after"]["shape"] == [2, 3]

    before[READERS], head[READERS] = SOURCE[READERS], BAD
    head[PYTHON] = INFERRING_CONSUMER.replace("detect_colspecs(infer_nrows=infer_nrows, skiprows=skiprows)", "detect_other()")
    [projection_only] = pandas_fwf_observations(location, read)
    assert projection_only["rejects_projection"]
