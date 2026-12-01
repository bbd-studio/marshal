import json
import subprocess

import pytest

from marshal_core.review_dotnet_configuration import (
    dotnet_byte_rebind_observations, dotnet_empty_array_observations, dotnet_generated_empty_observations,
)
from marshal_core.review_git import review_git
from marshal_core.review_git_native_contracts import native_contract_observations
from marshal_core.review_rust_slice_contract import rust_slice_contract_observations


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


JSON_PARSER = "src/libraries/Microsoft.Extensions.Configuration.Json/src/JsonConfigurationFileParser.cs"
CONFIG_BINDER = "src/libraries/Microsoft.Extensions.Configuration.Binder/src/ConfigurationBinder.cs"
DOTNET_JSON = """
private void VisitValue(JsonElement value) {
    switch (value.ValueKind) {
        case JsonValueKind.Array: VisitArrayElement(value); break;
    }
}
private void VisitArrayElement(JsonElement element) {
    int index = 0;
    foreach (JsonElement item in element.EnumerateArray()) {
        VisitValue(item);
        index++;
    }
    SetEmptyIfElementIsEmpty(isEmpty: index == 0);
}
private void SetEmptyIfElementIsEmpty(bool isEmpty) {
    if (isEmpty && _paths.Count > 0) {
        _data[_paths.Peek()] = string.Empty;
    }
}
"""
DOTNET_BINDER = """
private static void BindInstance(Type type, BindingPoint bindingPoint, IConfiguration config,
                                 bool isParentCollection) {
    bool isConfigurationExist = configSection.TryGetValue(key: null, out configValue);
    if (config.GetChildren().Any()) {
        BindChildren();
    } else {
        if (!string.IsNullOrEmpty(configValue)) {
            BindScalar();
        } else {
            if (isParentCollection && bindingPoint.Value is null) {
                BindParent();
            } else if (isConfigurationExist && bindingPoint.Value is null) {
                if (type.IsArray || IsImmutableArrayCompatibleInterface(type)) {
                    bindingPoint.TrySetValue(configValue is null ? null : Array.CreateInstance(type.GetElementType()!, 0));
                }
            }
        }
    }
}
private static bool IsImmutableArrayCompatibleInterface(Type type) {
    if (!type.IsInterface || !type.IsConstructedGenericType) { return false; }
    Type genericTypeDefinition = type.GetGenericTypeDefinition();
    return genericTypeDefinition == typeof(IEnumerable<>)
        || genericTypeDefinition == typeof(IReadOnlyCollection<>)
        || genericTypeDefinition == typeof(IReadOnlyList<>);
}
"""
DOTNET_FIXED = DOTNET_BINDER.replace(
    "Array.CreateInstance(type.GetElementType()!, 0)",
    "Array.CreateInstance(type.IsArray ? type.GetElementType()! : type.GetGenericArguments()[0], 0)",
)


def test_dotnet_empty_array_requires_the_marker_and_the_vulnerable_leaf_transition():
    files = {JSON_PARSER: DOTNET_JSON, CONFIG_BINDER: DOTNET_BINDER}
    before = {**files, CONFIG_BINDER: DOTNET_FIXED}

    def read(side, path):
        return (before if side == "base" else files)[path].splitlines(keepends=True)

    binder_line = next(i for i, line in enumerate(DOTNET_BINDER.splitlines(), 1) if "Array.CreateInstance" in line)
    parser_line = next(i for i, line in enumerate(DOTNET_JSON.splitlines(), 1) if "isEmpty: index" in line)
    changed = {CONFIG_BINDER: {binder_line: "changed_line"}, JSON_PARSER: {parser_line: "changed_line"}}
    row, = dotnet_empty_array_observations(changed, read)
    assert row["line"] == row["allocation"]["line"] == binder_line
    assert row["parser"]["line"] == parser_line
    assert row["leaf_if_unset"]["outcome"] == "ArgumentNullException(elementType)"
    before[CONFIG_BINDER] = DOTNET_BINDER
    assert not dotnet_empty_array_observations(changed, read)
    before[JSON_PARSER] = DOTNET_JSON.replace("string.Empty", "null")
    [parser_change] = dotnet_empty_array_observations({JSON_PARSER: changed[JSON_PARSER]}, read)
    assert parser_change["path"] == JSON_PARSER and parser_change["line"] == parser_line
    files[CONFIG_BINDER] = DOTNET_FIXED
    assert not dotnet_empty_array_observations(changed, read)
    before[JSON_PARSER] = DOTNET_JSON
    fixed, = dotnet_empty_array_observations(changed, read)
    assert fixed["repair"] and fixed["leaf_if_unset"]["outcome"] == "empty array"
    files[CONFIG_BINDER] = DOTNET_BINDER.replace("if (!string.IsNullOrEmpty(configValue))", "if (IsEmpty(configValue))")
    assert not dotnet_empty_array_observations(changed, read)


def test_dotnet_generated_empty_guard_requires_matching_emitter_and_baselines():
    emitter = "src/libraries/Microsoft.Extensions.Configuration.Binder/gen/Emitter/CoreBindingHelpers.cs"
    generated = ("src/libraries/Microsoft.Extensions.Configuration.Binder/tests/SourceGenerationTests/Baselines/"
                 "netcoreapp/ConfigurationBinder/Version1/GetValue.generated.txt")
    emit = '''
private void EmitGetValueCoreMethod() {
    EmitStartBlock($"if ({Identifier.TryGetConfigurationValue}({Identifier.section}, {Identifier.key}: null, out string? {Identifier.value}) && !string.IsNullOrEmpty({Identifier.value}))");
}
'''
    code = '''
public static T? GetValue<T>(this IConfiguration configuration, string key)
    => (T?)(BindingExtensions.GetValueCore(configuration, typeof(T), key) ?? default(T));
public static T? GetValue<T>(this IConfiguration configuration, string key, T defaultValue)
    => (T?)(BindingExtensions.GetValueCore(configuration, typeof(T), key) ?? defaultValue);
public static object? GetValueCore(this IConfiguration configuration, Type type, string key) {
    ArgumentNullException.ThrowIfNull(configuration);
    IConfigurationSection section = configuration.GetSection(key);
    if (TryGetConfigurationValue(section, key: null, out string? value) && !string.IsNullOrEmpty(value)) {
        if (type == typeof(int)) { return ParseInt(value, section.Path); }
        else if (type == typeof(byte[])) { return ParseByteArray(value, section.Path); }
    }
    return null;
}
public static int ParseInt(string value, string? path) {
    try { return int.Parse(value, NumberStyles.Integer, CultureInfo.InvariantCulture); }
    catch (Exception exception) { throw new InvalidOperationException("integer", exception); }
}
public static byte[] ParseByteArray(string value, string? path) {
    try { return Convert.FromBase64String(value); }
    catch (Exception exception) { throw new InvalidOperationException("bytes", exception); }
}
'''
    head = {emitter: emit, generated: code}
    base = {
        emitter: emit.replace("!string.IsNullOrEmpty({Identifier.value})", "{Identifier.value} is not null"),
        generated: code.replace("!string.IsNullOrEmpty(value)", "value is not null"),
    }
    inputs = {"base": base, "head": head}

    def read(side, path):
        return inputs[side].get(path, "").splitlines(keepends=True)

    location = {emitter: {3: "changed_line"}}
    row, = dotnet_generated_empty_observations(location, read)
    assert row["line"] == 3 and row["skips_empty"]
    assert row["before"] == {"int": "InvalidOperationException", "byte_array": []}
    assert row["after"]["int"]["supplied_default_example"] == 23
    assert row["after"]["byte_array"] is None

    inputs.update(base=head, head=base)
    repair, = dotnet_generated_empty_observations(location, read)
    assert not repair["skips_empty"] and repair["after"] == row["before"]
    assert "reflection_reference" not in repair
    inputs["head"] = {**base, CONFIG_BINDER: """
public static object? GetValue(this IConfiguration configuration, Type type, string key, object? defaultValue) {
    ArgumentNullException.ThrowIfNull(configuration);
    ArgumentNullException.ThrowIfNull(type);
    IConfigurationSection section = configuration.GetSection(key);
    string? value = section.Value;
    if (value != null) { return ConvertValue(type, value, section.Path); }
    return defaultValue;
}
"""}
    with_reference, = dotnet_generated_empty_observations(location, read)
    assert with_reference["reflection_reference"]["path"] == CONFIG_BINDER
    inputs.update(base=base, head={**head, generated: base[generated]})
    assert not dotnet_generated_empty_observations(location, read)
    inputs["head"] = {**head, generated: code.replace("if (type == typeof(int))",
                                                     "if (value.Length > 20) { return 99; } if (type == typeof(int))")}
    assert not dotnet_generated_empty_observations(location, read)
    inputs["head"] = {**head, emitter: emit.replace("EmitStartBlock", "// EmitStartBlock")}
    assert not dotnet_generated_empty_observations(location, read)
    inputs["head"] = head
    assert not dotnet_generated_empty_observations({emitter: {3: "context"}}, read)


def test_dotnet_byte_rebind_follows_the_complete_scalar_append_branch():
    original = """
private static void BindInstance(Type type, BindingPoint bindingPoint, IConfiguration config) {
    if (isConfigurationExist && TryConvertValue(type, configValue, section?.Path, out object? convertedValue, out Exception? error)) {
        if (error != null) { throw error; }
        bindingPoint.TrySetValue(convertedValue);
        return;
    }
}
private static bool TryConvertValue(Type type, string? value, string? path, out object? result, out Exception? error) {
    if (type == typeof(byte[])) {
        try { if (value is not null) { result = value == string.Empty ? Array.Empty<byte>() : Convert.FromBase64String(value); } }
        catch (FormatException ex) { error = new InvalidOperationException(message, ex); }
        return true;
    }
}
"""
    branch = """
        if (type == typeof(byte[]) && bindingPoint.Value is byte[] old && old.Length > 0) {
            if (convertedValue is byte[] next && next.Length > 0) {
                Array merged = Array.CreateInstance(type.GetElementType()!, old.Length + next.Length);
                Array.Copy(old, merged, old.Length);
                Array.Copy(next, 0, merged, old.Length, next.Length);
                bindingPoint.TrySetValue(merged);
            }
            return;
        }
"""
    appended = original.replace("        bindingPoint.TrySetValue(convertedValue);", branch + "        bindingPoint .TrySetValue(convertedValue);")
    line = next(i for i, row in enumerate(appended.splitlines(), 1) if "old &&" in row)
    inputs = {"base": original, "head": appended}

    def read(side, path):
        assert path == CONFIG_BINDER
        return inputs[side].splitlines(keepends=True)

    changes = {CONFIG_BINDER: {line: "changed_line"}}
    [row] = dotnet_byte_rebind_observations(changes, read)
    assert row["appends"] and row["line"] == line
    assert row["second_bind"]["append"] == [255, 1, 2, 3, 1, 2, 3]
    assert row["empty_input_with_append"] == {"initialized": [255], "unset": []}
    assert not dotnet_byte_rebind_observations({CONFIG_BINDER: {line: "context"}}, read)
    inputs["head"] = appended.replace("Copy(next, 0, merged, old.Length, next.Length)", "Copy(next, 0, merged, 0, next.Length)")
    assert not dotnet_byte_rebind_observations(changes, read)
    inputs.update(base=appended, head=original)
    [repair] = dotnet_byte_rebind_observations(changes, read)
    assert not repair["appends"]


FRAME = "crates/polars-core/src/frame/mod.rs"
HELPER = "crates/polars-core/src/utils/mod.rs"
JOIN_ARGS = "crates/polars-ops/src/frame/join/args.rs"
JOIN = "crates/polars-ops/src/frame/window.rs"
SOURCES = {
    JOIN_ARGS: "pub struct JoinArgs { pub slice: Option<(i64, usize)>, }\n",
    FRAME: """
impl DataFrame {
    pub fn slice(&self, offset: i64, length: usize) -> Self {
        let cols = self.apply_columns(|s| s.slice(offset, length));
        let (_, length) = slice_offsets(offset, length, self.height());
        Self::from_parts(cols, length)
    }
}
""",
    HELPER: """
pub fn slice_offsets(offset: i64, length: usize, array_len: usize) -> (usize, usize) {
    let signed_start_offset = if offset < 0 {
        offset.saturating_add_unsigned(array_len as u64)
    } else {
        offset
    };
    let signed_stop_offset = signed_start_offset.saturating_add_unsigned(length as u64);
    let signed_array_len: i64 = array_len.try_into().expect("invalid array length");
    let clamped_start_offset = signed_start_offset.clamp(0, signed_array_len);
    let clamped_stop_offset = signed_stop_offset.clamp(0, signed_array_len);
    let slice_start_idx = clamped_start_offset as usize;
    let slice_len = (clamped_stop_offset - clamped_start_offset) as usize;
    (slice_start_idx, slice_len)
}
""",
    JOIN: """
use polars_core::prelude::*;

fn join(args: crate::frame::join::JoinArgs) -> DataFrame {
    let mut matched = unsafe { DataFrame::new_unchecked_infer_height(vec![pair()]) };
    if let Some((start, amount)) = args.slice {
        matched = matched.slice(start, amount);
    }
    matched
}
""",
}
CAP = "matched = matched.slice(start, usize::min(amount, matched.height()));"


def test_rust_slice_examples_require_the_changed_call_and_the_known_bounds_helper():
    capped = SOURCES[JOIN].replace("matched = matched.slice(start, amount);", CAP)
    files = {**SOURCES, JOIN: capped}
    line = capped[:capped.index(CAP)].count("\n") + 1

    def read(side, path):
        assert side == "head"
        return files[path].splitlines(keepends=True)

    rows = rust_slice_contract_observations({JOIN: {line: "changed_line"}}, read)
    row, = rows
    assert row["line"] == line
    assert [(item["rows_with_cap"], item["rows_without_cap"]) for item in row["examples"]] == [
        (1, 2), (0, 2), (2, 2), (2, 2),
    ]
    assert not rust_slice_contract_observations({JOIN: {line: "context"}}, read)
    files[HELPER] = files[HELPER].replace("length as u64", "1")
    assert not rust_slice_contract_observations({JOIN: {line: "changed_line"}}, read)
    files.update(SOURCES)
    files[JOIN] = capped.replace(CAP, "if start >= 0 { " + CAP + " }")
    assert not rust_slice_contract_observations({JOIN: {line: "changed_line"}}, read)
    method = capped.replace("usize::min(amount, matched.height())", "amount.min(matched.height())")
    files[JOIN] = method.replace("crate::frame::join::JoinArgs", "UnknownArgs")
    assert not rust_slice_contract_observations({JOIN: {line: "changed_line"}}, read)
    files[JOIN] = method
    files[JOIN_ARGS] = SOURCES[JOIN_ARGS].replace("i64, usize", "i64, UnknownLength")
    assert not rust_slice_contract_observations({JOIN: {line: "changed_line"}}, read)


def test_polars_tail_route_requires_the_optimizer_and_in_memory_executor():
    join = "crates/polars-ops/src/frame/join/mod.rs"
    optimizer = "crates/polars-plan/src/plans/optimizer/mod.rs"
    files = {
        **SOURCES,
        join: SOURCES[JOIN].replace("fn join(", "fn _inner_join_from_series(")
        .replace("matched = matched.slice(start, amount);", CAP)
        .replace("    let mut matched", "    let need_sort = args.maintain_order != MaintainOrderJoin::None && !already_left_sorted;\n"
                 "    if need_sort {\n    let mut matched")
        .replace("    if let Some", "    matched.sort_in_place(columns, options)?;\n    if let Some")
        .replace("    matched\n}", "    matched\n    }\n}")
        + "\nJoinType::Inner => left_df._inner_join_from_series(left, args),\n",
        "crates/polars-lazy/src/frame/mod.rs": """
            pub fn tail(self, n: IdxSize) -> LazyFrame {
                let neg_tail = -(n as i64);
                self.slice(neg_tail, n)
            }
            Engine::InMemory | Engine::Gpu => { create_physical_plan(plan); }
        """,
        optimizer: "if opt_flags.slice_pushdown() { let mut slice_pushdown_opt = SlicePushDown::new(); }",
        "crates/polars-plan/src/plans/optimizer/slice_pushdown_lp.rs": """
            Arc::make_mut(&mut options).args.slice = Some((state.offset, state.len as usize));
            Ok(Join { options })
        """,
        "crates/polars-mem-engine/src/planner/lp.rs": "executors::JoinExec::new(input, options.args, config)",
        "crates/polars-mem-engine/src/executors/join.rs": "df_left._join_impl(input, self.args.clone())",
    }
    line = files[join][:files[join].index(CAP)].count("\n") + 1

    def read(side, path):
        assert side == "head"
        return files.get(path, "").splitlines(keepends=True)

    row, = rust_slice_contract_observations({join: {line: "changed_line"}}, read)
    assert len(row["public_tail_route"]) == 8
    files[optimizer] = ""
    without_route, = rust_slice_contract_observations({join: {line: "changed_line"}}, read)
    assert "public_tail_route" not in without_route and without_route["examples"] == row["examples"]


def test_rust_slice_checks_immutable_local_length_forwarding():
    origin = "let limited: usize = amount.min(matched.height());"
    call = "matched = matched.slice(start, forwarded);"
    variants = [
        (f"{origin}\n        let forwarded = limited;\n        {call}", True),
        (f"{origin}\n        let forwarded = limited;\n        let forwarded = amount;\n        {call}", False),
        (f"{origin}\n        let mut forwarded = limited;\n        forwarded = amount;\n        {call}", False),
        (f"{origin}\n        let forwarded = amount;\n        {call}", False),
        (f"{origin}\n        let start = 0;\n        let forwarded = limited;\n        {call}", False),
    ]
    for body, expected in variants:
        files = {**SOURCES, JOIN: SOURCES[JOIN].replace("matched = matched.slice(start, amount);", body)}
        line = files[JOIN][:files[JOIN].index(origin)].count("\n") + 1

        def read(side, path):
            assert side == "head"
            return files[path].splitlines(keepends=True)

        facts = rust_slice_contract_observations({JOIN: {line: "changed_line"}}, read)
        assert bool(facts) is expected
        if expected:
            row, = facts
            assert row["line"] == line and row["slice_line"] == line + 2
            assert [binding["line"] for binding in row["length_bindings"]] == [line, line+1]


@pytest.mark.parametrize("cap", ["usize::min(amount, matched.height())", "amount.min(matched.height())",
                                  "::std::cmp::min(amount, matched.height())"])
def test_rust_slice_examples_reach_the_group_that_changes_the_call(tmp_path, cap):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True).strip()

    def store(path, source):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "snapshot")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    for path, source in SOURCES.items():
        store(path, source)
    base = commit()
    call = f"matched = matched.slice(start, {cap});"
    capped = SOURCES[JOIN].replace("matched = matched.slice(start, amount);", call)
    store(JOIN, capped)
    store("docs/first.md", "x" * 2200)
    store("docs/second.md", "y" * 2200)
    head = commit()

    class Capture:
        name = "offline"

        def __init__(self):
            self.requests = []

        def complete(self, system, user, max_tokens):
            self.requests.append(json.loads(user))
            return '{"findings":[]}', {}

    model = Capture()
    report = review_git(tmp_path, base, head, model, check_native_contracts=True, split_large_patch=True,
                        max_calls=3, max_input_chars=3200)
    unit, = report["rust_slice_contract_units"]
    assert len(model.requests) == 3
    delivered = [request for request in model.requests if "Pinned Polars slice bounds" in request["related_source"]]
    request, = delivered
    assert call in request["patch"]
    assert unit["observations"][0]["path"] == JOIN
