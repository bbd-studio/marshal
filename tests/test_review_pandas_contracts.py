from textwrap import dedent

from marshal_core.review_pandas_contracts import (
    pandas_update_callers,
    pandas_update_guidance,
    pandas_update_observations,
)


def test_pandas_update_facts_require_frame_receiver_evidence():
    source = dedent("""\
        import pandas as pd

        def writeback(store, incoming: pd.DataFrame):
            if "value" not in store or store["value"].empty:
                store["value"] = incoming.reindex([0, 1])
            else:
                store["value"].update(incoming)

        def patch_mapping(cache, incoming: pd.DataFrame):
            cache.update(incoming)

        def overwritten(receiver: pd.DataFrame, incoming: pd.DataFrame):
            receiver = {}
            receiver.update(incoming)
    """)
    changed = {"values.py": {line: "changed_line" for line in (7, 10, 14)}}
    observations = pandas_update_observations(changed, lambda *_: source.splitlines(keepends=True))
    assert observations == [{"path": "values.py", "line": 7, "receiver": "store['value']",
                             "function": "writeback", "empty_receiver_guard_line": 4}]


def test_pandas_update_caller_resolves_import_alias():
    sources = {
        "other.py": "from alternate import writeback\nwriteback(values)\n",
        "pipeline.py": "from values import writeback as store\ndef assign(result):\n    store(result)\n",
    }
    rows = [{"path": "values.py", "line": 7, "receiver": "current", "function": "writeback"}]
    (caller,) = pandas_update_callers(
        rows,
        lambda _: list(sources),
        lambda _, path: sources[path].splitlines(keepends=True),
    )
    assert (caller["path"], caller["function"], caller["call_line"]) == ("pipeline.py", "assign", 3)


def test_pandas_update_observations_distinguish_prepared_labels():
    source = dedent("""\
        from pandas import DataFrame

        def writeback(previous: DataFrame, totals: DataFrame):
            result = previous.copy()
            result.loc[totals.index, totals.columns] = 0
            result.update(totals)
    """)
    locations = {"values.py": {6: "changed_line"}}
    rows = pandas_update_observations(locations, lambda *_: source.splitlines(keepends=True))
    assert rows[0]["label_initialization_line"] == 5
    assert "prepared_receiver_example" in pandas_update_guidance(rows)
    assert "after_reindex_to_incoming_columns_and_fillna_zero" not in pandas_update_guidance(rows)
    unrelated = source.replace("result.loc", "other.loc")
    rows = pandas_update_observations(locations, lambda *_: unrelated.splitlines(keepends=True))
    assert "label_initialization_line" not in rows[0]
