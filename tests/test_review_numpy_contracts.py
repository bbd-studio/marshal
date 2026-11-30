from textwrap import dedent

from marshal_core.review_numpy_contracts import numpy_finiteness_observations, numpy_membership_observations


def _observations(source, path):
    lines = source.splitlines(keepends=True)
    changed = {line: "changed_line" for line in range(1, len(lines) + 1)}
    return numpy_finiteness_observations({path: changed}, lambda *_: lines)


def test_numpy_finiteness_follows_the_cython_conversion():
    source = dedent("""\
        import numpy as np
        cdef class Tree:
            def query(self, x):
                cdef:
                    np.ndarray x_arr = np.ascontiguousarray(x, dtype=np.float64)
                if not np.isfinite(x).all():
                    raise ValueError("nonfinite")
    """)
    (row,) = _observations(source, "tree.pyx")
    assert row == {"file": "tree.pyx", "line": 6, "conversion_line": 5,
                   "function": "query", "guard_input": "x", "float_array": "x_arr"}
    assert _observations(source.replace("isfinite(x)", "isfinite(x_arr)"), "tree.pyx") == []


def test_numpy_finiteness_skips_rebinding_and_unexecuted_conversion():
    source = dedent("""\
        import numpy as np
        def query(values):
            clean = np.asarray(values, dtype=np.float64)
            if not np.isfinite(values).all():
                raise ValueError("nonfinite")
    """)
    assert _observations(source, "query.py")
    rebound = source.replace("    if not", "    values = clean\n    if not")
    assert not _observations(rebound, "query.py")
    sibling = source.replace("    clean", "    if enabled:\n        clean").replace(
        "    if not", "    else:\n        if not",
    ).replace('        raise ValueError', '            raise ValueError')
    assert not _observations(sibling, "query.py")


def test_numpy_membership_preserves_an_explicit_type_error_fallback():
    source = dedent("""\
        from numpy import isin as membership

        def classify(series):
            try:
                is_binary = bool(membership(series.dropna(), [0, 1]).all())
            except TypeError:
                is_binary = False
            return is_binary
    """)
    locations = {"rules.py": {5: "changed_line"}}

    def observations(text):
        return numpy_membership_observations(locations, lambda *_: text.splitlines(keepends=True))

    assert observations(source) == []
    propagating = source.replace("is_binary = False", "raise")
    assert observations(propagating) == [{
        "file": "rules.py", "line": 5, "input": "series", "api": "numpy.isin",
        "expression": "membership(series.dropna(), [0, 1])",
    }]
    assert observations(propagating.replace("[0, 1]", "[0, 1, 2]")) == []
