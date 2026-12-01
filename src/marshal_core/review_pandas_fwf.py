"""Recognize fixed-width entry validation that rejects projection or inference."""

import ast
from typing import NamedTuple


_READERS = "pandas/io/parsers/readers.py"
_PYTHON = "pandas/io/parsers/python_parser.py"
_BASE = "pandas/io/parsers/base_parser.py"
_ERROR = "Length of colspecs must match length of names"
_MISMATCH = "len(names) + len_index != len(colspecs)"
_USECOLS_GUARD = "kwds.get('usecols') is None"
_INFER_GUARD = "colspecs != 'infer'"
_TAIL = (
    "kwds['colspecs'] = colspecs",
    "kwds['infer_nrows'] = infer_nrows",
    "kwds['engine'] = 'python-fwf'",
    "return _read(filepath_or_buffer, kwds)",
)
_PREPARE = tuple(ast.unparse(node) for node in ast.parse("""
if colspecs is None and widths is None:
    raise ValueError("Must specify either colspecs or widths")
elif colspecs not in (None, "infer") and widths is not None:
    raise ValueError("You must specify only one of 'widths' and 'colspecs'")
if widths is not None:
    colspecs, col = [], 0
    for w in widths:
        colspecs.append((col, col + w))
        col += w
""").body)
_INDEX_COUNT = tuple(ast.unparse(node) for node in ast.parse("""
len_index = 0
if kwds.get("index_col") is not None:
    index_col: Any = kwds.get("index_col")
    if index_col is not False:
        if not is_list_like(index_col):
            len_index = 1
        else:
            len_index = len(index_col)
""").body)


class _Entry(NamedTuple):
    rejects_projection: bool
    rejects_inference: bool
    guard: ast.If | None
    outer_guard: ast.If | None


def _named(parent, kind, name):
    candidates = [node for node in parent.body if isinstance(node, kind) and node.name == name]
    return candidates[0] if len(candidates) == 1 else None


def _module(read, side, path):
    try:
        return ast.parse("".join(read(side, path)))
    except (SyntaxError, ValueError, RecursionError):
        return None


def _if(node, condition):
    return isinstance(node, ast.If) and not node.orelse and ast.unparse(node.test) == condition


def _entry(tree):
    entry = _named(tree, ast.FunctionDef, "read_fwf")
    if entry is None:
        return None
    args = entry.args
    if (args.kwarg is None or args.kwarg.arg != "kwds" or args.posonlyargs or args.kwonlyargs or args.vararg
            or [argument.arg for argument in args.args] != ["filepath_or_buffer", "colspecs", "widths", "infer_nrows"]
            or [ast.unparse(value) for value in args.defaults] != ["'infer'", "None", "100"]):
        return None
    decorator = "deprecate_nonkeyword_arguments(version=None, allowed_args=['filepath_or_buffer'], stacklevel=2)"
    if entry.decorator_list and list(map(ast.unparse, entry.decorator_list)) != [decorator]:
        return None
    body = entry.body[1:] if ast.get_docstring(entry, clean=False) is not None else entry.body
    if tuple(map(ast.unparse, body[:2])) != _PREPARE or tuple(map(ast.unparse, body[-4:])) != _TAIL:
        return None
    middle = body[2:-4]
    if middle and ast.unparse(middle[0]) == "assert colspecs is not None":
        middle = middle[1:]
    if not middle:
        return _Entry(False, False, None, None)
    if len(middle) != 2 or ast.unparse(middle[0]) != "names = kwds.get('names')":
        return None
    group = middle[1]
    if not _if(group, "names is not None") or len(group.body) != 1:
        return None
    gate, = group.body
    outer = None
    infer_exempt = False
    # Both a direct length check and pandas' index-aware form are exercised by the controls.
    mismatch = "len(names) != len(colspecs)"
    if (_if(gate, mismatch) or _if(gate, f"{mismatch} and {_INFER_GUARD}")) and (
        len(gate.body) == 3 and tuple(map(ast.unparse, gate.body[:2])) == _INDEX_COUNT
    ):
        outer = gate
        infer_exempt = _if(outer, f"{mismatch} and {_INFER_GUARD}")
        gate = outer.body[-1]
        mismatch = _MISMATCH
    if not isinstance(gate, ast.If) or gate.orelse or tuple(map(ast.unparse, gate.body)) != (f"raise ValueError({_ERROR!r})",):
        return None
    terms = (gate.test.values if isinstance(gate.test, ast.BoolOp) and isinstance(gate.test.op, ast.And)
             else [gate.test])
    terms = [ast.unparse(term) for term in terms]
    if (mismatch not in terms or len(set(terms)) != len(terms)
            or set(terms) - {mismatch, _USECOLS_GUARD, _INFER_GUARD}):
        return None
    return _Entry(_USECOLS_GUARD not in terms, not infer_exempt and _INFER_GUARD not in terms, gate, outer)


def _source_node(scope, kind, text):
    if scope is None:
        return None
    return next((node for node in ast.walk(scope) if isinstance(node, kind) and ast.unparse(node) == text), None)


class _Dispatch(NamedTuple):
    engine: ast.Dict
    fixed: ast.ClassDef
    consumer: ast.ClassDef


def _dispatch_route(readers, parser):
    read = _named(readers, ast.FunctionDef, "_read")
    reader = _named(readers, ast.ClassDef, "TextFileReader")
    if read is None or reader is None or not _source_node(read, ast.Call, "TextFileReader(filepath_or_buffer, **kwds)"):
        return None
    importer = next((node for node in readers.body if isinstance(node, ast.ImportFrom)
                     and node.module == "pandas.io.parsers.python_parser"
                     and any(part.name == "FixedWidthFieldParser" and part.asname is None for part in node.names)), None)
    dispatch = _named(reader, ast.FunctionDef, "_make_engine")
    engines = None
    if dispatch is not None:
        for statement in dispatch.body:
            writes = statement.targets if isinstance(statement, ast.Assign) else (
                [statement.target] if isinstance(statement, ast.AnnAssign) else []
            )
            if len(writes) == 1 and ast.unparse(writes[0]) == "mapping" and isinstance(statement.value, ast.Dict):
                if any(isinstance(key, ast.Constant) and key.value == "python-fwf"
                       and isinstance(value, ast.Name) and value.id == "FixedWidthFieldParser"
                       for key, value in zip(statement.value.keys, statement.value.values, strict=True)):
                    engines = statement.value
                    break
    if importer is None or engines is None or not any(
        _source_node(dispatch, ast.Call, f"mapping[engine]({argument}, **self.options)") for argument in ("f", "self.f")
    ):
        return None
    reader_init = _named(reader, ast.FunctionDef, "__init__")
    if not _source_node(reader_init, ast.Assign, "self.options, self.engine = self._clean_options(options, engine)"):
        return None
    if not any(_source_node(reader_init, ast.Assign, statement) for statement in (
        "self._engine = self._make_engine(self.engine)", "self._engine = self._make_engine(f, self.engine)",
    )):
        return None
    fixed = _named(parser, ast.ClassDef, "FixedWidthFieldParser")
    consumer = _named(parser, ast.ClassDef, "PythonParser")
    if fixed is None or consumer is None:
        return None
    if [ast.unparse(node) for node in fixed.bases] != ["PythonParser"] or (
        [ast.unparse(node) for node in consumer.bases] != ["ParserBase"]
    ):
        return None
    fixed_init = _named(fixed, ast.FunctionDef, "__init__")
    if fixed_init is None or tuple(map(ast.unparse, fixed_init.body)) != (
        "self.colspecs = kwds.pop('colspecs')",
        "self.infer_nrows = kwds.pop('infer_nrows')",
        "PythonParser.__init__(self, f, **kwds)",
    ):
        return None
    python_init = _named(consumer, ast.FunctionDef, "__init__")
    if not any(_source_node(python_init, ast.Call, call) for call in (
        "ParserBase.__init__(self, kwds)", "super().__init__(kwds)",
    )):
        return None
    return _Dispatch(engines, fixed, consumer)


def _projection_route(dispatch, base):
    if base is None or (base_class := _named(base, ast.ClassDef, "ParserBase")) is None:
        return []
    init = _named(base_class, ast.FunctionDef, "__init__")
    validation = _named(base_class, ast.FunctionDef, "_validate_usecols_arg")
    take = _named(dispatch.consumer, ast.FunctionDef, "_handle_usecols")
    infer = _named(dispatch.consumer, ast.FunctionDef, "_infer_columns")
    options = _source_node(init, ast.Assign, "self.usecols, self.usecols_dtype = self._validate_usecols_arg(kwds['usecols'])")
    subset = next((node for node in ast.walk(infer) if isinstance(node, ast.If) and
                   ast.unparse(node.test) == "self.usecols is None or len(names) >= num_original_columns"), None) if infer else None
    if subset is None or len(subset.orelse) < 3:
        return []
    cardinality, select, names, *_ = subset.orelse
    if (not _if(cardinality, "not callable(self.usecols) and len(names) != len(self.usecols)")
            or not any(isinstance(node, ast.Raise) for node in cardinality.body)
            or ast.unparse(select) != "self._handle_usecols([names], names, ncols)"
            or ast.unparse(names) != "columns = [names]"):
        return []
    if options is None or cardinality is None or not _source_node(
        validation, ast.Compare, "usecols_dtype not in ('empty', 'integer', 'string')",
    ):
        return []
    if not _source_node(take, ast.Assign, "col_indices = self.usecols"):
        return []
    return [
        {"path": _READERS, "line": dispatch.engine.lineno},
        {"path": _BASE, "line": options.lineno},
        {"path": _PYTHON, "line": cardinality.lineno},
    ]


def _inference_route(dispatch, parser):
    init = _named(dispatch.consumer, ast.FunctionDef, "__init__")
    if not any(_source_node(init, ast.Call, f"self._make_reader({stream})") for stream in ("f", "self.handles.handle")):
        return []
    maker = _named(dispatch.fixed, ast.FunctionDef, "_make_reader")
    make_reader = _source_node(maker, ast.Assign,
                               "self.data = FixedWidthReader(f, self.colspecs, self.delimiter, self.comment, "
                               "self.skiprows, self.infer_nrows)")
    reader = _named(parser, ast.ClassDef, "FixedWidthReader")
    if make_reader is None or reader is None:
        return []
    reader_init = _named(reader, ast.FunctionDef, "__init__")
    detect = next((node for node in reader_init.body if isinstance(node, ast.If)
                   and ast.unparse(node.test) == "colspecs == 'infer'"), None) if reader_init else None
    if detect is None or tuple(map(ast.unparse, detect.body)) != (
        "self.colspecs = self.detect_colspecs(infer_nrows=infer_nrows, skiprows=skiprows)",
    ) or tuple(map(ast.unparse, detect.orelse)) != ("self.colspecs = colspecs",):
        return []
    inference = _named(reader, ast.FunctionDef, "detect_colspecs")
    if (not _source_node(inference, ast.Assign, "rows = self.get_rows(infer_nrows, skiprows)")
            or not _source_node(inference, ast.Assign, "edge_pairs = list(zip(edges[::2], edges[1::2]))")
            or not _source_node(inference, ast.Return, "return edge_pairs")):
        return []
    return [{"path": _READERS, "line": dispatch.engine.lineno},
            {"path": _PYTHON, "line": make_reader.lineno}, {"path": _PYTHON, "line": detect.lineno}]


def _changed_guard(changes, head, inference=False):
    nodes = (head.outer_guard, head.guard) if inference else (head.guard,)
    return next((line for node in nodes if node is not None
                 for line in range(node.test.lineno, node.test.end_lineno + 1)
                 if changes.get(line) == "changed_line"), None) or next(
        (line for line in range(head.guard.lineno, head.guard.end_lineno + 1)
         if changes.get(line) == "changed_line"), None
    )


def pandas_fwf_observations(locations, read):
    """Recognize confirmed projection or inference changes at the reader entry."""
    changes = locations.get(_READERS)
    if not changes:
        return []
    before_tree, head_tree = (_module(read, side, _READERS) for side in ("base", "head"))
    if before_tree is None or head_tree is None:
        return []
    before, head = _entry(before_tree), _entry(head_tree)
    if before is None or head is None or head.guard is None:
        return []
    projection = (None if before.rejects_projection == head.rejects_projection else _changed_guard(changes, head))
    inference = (None if before.rejects_inference == head.rejects_inference else _changed_guard(changes, head, inference=True))
    if projection is None and inference is None:
        return []
    selection_route, inference_route = [], []
    for side, tree in (("base", before_tree), ("head", head_tree)):
        parser = _module(read, side, _PYTHON)
        if parser is None or (dispatch := _dispatch_route(tree, parser)) is None:
            return []
        if projection is not None and not (selection_route := _projection_route(dispatch, _module(read, side, _BASE))):
            projection = None
        if inference is not None and not (inference_route := _inference_route(dispatch, parser)):
            inference = None
    valid = {"columns": ["a", "c"], "rows": [[1, 3], [4, 6]]}
    rejected = {"exception": "ValueError", "message": _ERROR, "entered_parser": False}
    runtime = "frozen read_fwf entry and pandas 2.3.3 downstream parser"
    rows = []
    if projection is not None:
        rows.append({"path": _READERS, "line": projection, "consumer": selection_route,
                     "rejects_projection": head.rejects_projection,
                     "input": {"widths": [3, 3, 3], "names": ["a", "c"], "usecols": [0, 2], "index_col": False, "header": None},
                     "before": rejected if before.rejects_projection else valid,
                     "after": rejected if head.rejects_projection else valid,
                     "runtime_reference": runtime,
                     "parser_control": "names=['a'] with usecols=[0,2] is rejected downstream"})
    if inference is not None:
        inferred = {"columns": ["a", "b", "c"], "shape": [2, 3]}
        rows.append({"path": _READERS, "line": inference, "consumer": inference_route,
                     "rejects_inference": head.rejects_inference, "sentinel": "infer", "sentinel_length": len("infer"),
                     "input": {"names": ["a", "b", "c"], "infer_nrows": 1, "index_col": False, "header": None},
                     "before": rejected if before.rejects_inference else inferred,
                     "after": rejected if head.rejects_inference else inferred,
                     "runtime_reference": runtime,
                     "parser_control": "explicit three widths or omitted names work; five names reach the parser"})
    return rows


def pandas_fwf_regression(row):
    return row.get("rejects_projection", False) or row.get("rejects_inference", False)


def pandas_fwf_guidance(rows):
    controls = []
    if any(row.get("rejects_projection") for row in rows):
        controls.append(
            "Pinned read_fwf projection control: three explicit widths [3,3,3], header=None, index_col=False, "
            "usecols=[0,2], names=['a','c']. The previous entry forwarded it and the parser returns a,c. "
            "The new length guard rejects those two names before parsing because there are three colspecs. "
            "Three names for all three fields still work. With one name and two selected fields, "
            "the downstream parser itself rejects the mismatch."
        )
    if any(row.get("rejects_inference") for row in rows):
        controls.append(
            "Pinned read_fwf default control: a three-field file, names=['a','b','c'], header=None, index_col=False; "
            "widths and colspecs omitted. At entry validation colspecs='infer' is a string, len(colspecs)=5, "
            "and len(names)=3. This raises ValueError before width inference. The previous entry forwarded 'infer' "
            "and returned three columns. Explicit three widths and inference without names still pass."
        )
    return "\n".join(controls)
