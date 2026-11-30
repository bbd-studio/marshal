from marshal_core.review_git_native_contracts import native_contract_observations


def test_native_contract_requires_a_changed_nearby_slot_or_none():
    source = [
        "void *bind(void *obj) {\n",
        "    if (obj == NULL)\n",
        "        obj = Py_None;\n",
        "    descriptor = Py_TYPE(target)->tp_descr_get(target, obj, type);\n",
        "}\n",
        "\n",
        "int unrelated = 1;\n",
    ]

    def read(side, path):
        assert side == "head" and path == "src/wrapper.c"
        return source

    assert native_contract_observations({"src/wrapper.c": {7: "changed_line"}}, read) == []
    rows = native_contract_observations({"src/wrapper.c": {3: "changed_line", 4: "changed_line"}}, read)
    assert len(rows) == 1 and rows[0]["line"] == 4
    assert rows[0]["observations"][-1]["outcome"] == "raises TypeError"
