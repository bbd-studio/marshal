from marshal_core.review_js_value_contracts import js_value_contracts


def test_changed_option_retrieves_actual_runtime_conversion():
    sources = {
        "form.ts": "export const schema = [{ validateAs: 'list' }];\n",
        "validation.ts": (
            "export const submitted = (raw, field) => convertField(raw, field.validateAs);\n"
        ),
        "conversion.ts": (
            "export function convertField(raw, type) {\n"
            "  switch (type) {\n"
            "    case 'list': return JSON.parse(raw);\n"
            "    case 'flag': return false;\n"
            "  }\n"
            "}\n"
        ),
    }

    def git(*args, **kwargs):
        assert kwargs["allow_no_match"]
        pattern = args[args.index("-e") + 1]
        path = "validation.ts" if pattern == ".validateAs" else "conversion.ts"
        return f"pinned:{path}\0"

    def read(side, path):
        assert side == "head"
        return sources[path].splitlines(keepends=True)

    rows = js_value_contracts({"form.ts": {1: "changed_line"}}, read, "pinned", git)
    assert len(rows) == 1
    assert rows[0]["path"] == "validation.ts"
    assert rows[0]["matching_implementation_branches"] == [
        {"path": "conversion.ts", "line": 3, "source": "case 'list': return JSON.parse(raw);"}
    ]
    assert not js_value_contracts({"form.ts": {2: "changed_line"}}, read, "pinned", git)


def test_collection_validation_reader_remains_available_when_conversion_is_indirect():
    from marshal_core.review_js_value_contracts import _related_option_readers
    from marshal_core.review_js_dependencies import _tree

    source = """function validateCollection(fields, data) {
  const shape = new Map();
  for (const field of fields) {
    if (field.validateAs) shape.set(field.name, field.validateAs);
  }
  for (const entry of data) {
    for (const name of Object.keys(entry)) entry[name] = convert(entry[name], shape.get(name));
  }
}
"""
    rows = _related_option_readers(_tree("schema.ts", source), "validateAs")
    assert len(rows) == 1
    assert "for (const entry of data)" in rows[0]["source"]
