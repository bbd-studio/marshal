"""Recognize premature length caps against the pinned Polars slice contract."""

import json
import re
from typing import NamedTuple

from marshal_core.review_rust_forwarding import _arguments, _masked


_FRAME = "crates/polars-core/src/frame/mod.rs"
_UTILITY = "crates/polars-core/src/utils/mod.rs"
_JOIN = "crates/polars-ops/src/frame/join"
_BINDING = re.compile(r"let\s+(\w+)\s*(?::\s*usize\s*)?=\s*([^;{}]{1,240});\s*")
_CALL = re.compile(
    r"\bif\s+let\s+Some\s*\(\s*\(\s*(?P<offset>\w+)\s*,\s*(?P<length>\w+)\s*\)\s*\)"
    r"\s*=\s*(?P<owner>\w+)\s*\.\s*slice\s*\{\s*"
    rf"(?P<bindings>(?:{_BINDING.pattern}){{0,4}})"
    r"(?P<call>(?P<receiver>\w+)\s*=\s*(?P=receiver)\s*\.\s*slice\s*\()"
)
_SEMICOLON = re.compile(r"\s*;")
_FUNCTION = re.compile(r"\bfn\s+(\w+)\s*\(")
_JOIN_ARGS = re.compile(r"\bpub\s+struct\s+JoinArgs\s*\{")
_SLICE_FIELD = re.compile(r"pub\s+slice\s*:\s*Option\s*<\s*\(\s*i64\s*,\s*usize\s*\)\s*>")
_PUBLIC_ROUTE = (
    ("crates/polars-lazy/src/frame/mod.rs", r"self\.slice\(neg_tail,\s*n\)",
     r"fn\s+tail\(self,\s*n:\s*IdxSize\)\s*->\s*LazyFrame\s*\{\s*"
     r"let\s+neg_tail\s*=\s*-\(n\s+as\s+i64\);\s*self\.slice\(neg_tail,\s*n\)\s*\}"),
    ("crates/polars-lazy/src/frame/mod.rs", r"\bEngine::InMemory\s*\|\s*Engine::Gpu\s*=>",
     r"\bEngine::InMemory\s*\|\s*Engine::Gpu\s*=>[\s\S]{0,1600}\bcreate_physical_plan\("),
    ("crates/polars-plan/src/plans/optimizer/mod.rs", r"if\s+opt_flags\.slice_pushdown\(\)",
     r"if\s+opt_flags\.slice_pushdown\(\)\s*\{\s*let\s+mut\s+slice_pushdown_opt\s*=\s*SlicePushDown::new\(\)"),
    ("crates/polars-plan/src/plans/optimizer/slice_pushdown_lp.rs", r"\.args\.slice\s*=\s*Some",
     r"Arc::make_mut\(&mut\s+options\)\.args\.slice\s*=\s*Some\(\(state\.offset,\s*state\.len\s+as\s+usize\)\);\s*Ok\(Join\s*\{"),
    ("crates/polars-mem-engine/src/planner/lp.rs", r"executors::JoinExec::new\(",
     r"executors::JoinExec::new\([^)]*\boptions\.args\s*,[^)]*\)"),
    ("crates/polars-mem-engine/src/executors/join.rs", r"df_left\._join_impl\(",
     r"df_left\._join_impl\([\s\S]{0,600}\bself\.args\.clone\(\)"),
)
_SLICE = re.compile(r"\bpub\s+fn\s+slice\s*\(\s*&self\s*,\s*offset:\s*i64\s*,\s*length:\s*usize\s*\)"
                    r"\s*->\s*Self\s*\{")
_HELPER = re.compile(r"\bpub\s+fn\s+slice_offsets\s*\(\s*offset:\s*i64\s*,\s*length:\s*usize\s*,"
                     r"\s*array_len:\s*usize\s*\)\s*->\s*\(\s*usize\s*,\s*usize\s*\)\s*\{")
_SLICE_OFFSETS_BODY = """
    let signed_start_offset = if offset < 0 {
        offset.saturating_add_unsigned(array_len as u64)
    } else { offset };
    let signed_stop_offset = signed_start_offset.saturating_add_unsigned(length as u64);
    let signed_array_len: i64 = array_len.try_into().expect();
    let clamped_start_offset = signed_start_offset.clamp(0, signed_array_len);
    let clamped_stop_offset = signed_stop_offset.clamp(0, signed_array_len);
    let slice_start_idx = clamped_start_offset as usize;
    let slice_len = (clamped_stop_offset - clamped_start_offset) as usize;
    (slice_start_idx, slice_len)
"""


def _function_body(read, path, signature):
    code = _masked("".join(read("head", path)))
    matches = list(signature.finditer(code))
    if len(matches) != 1:
        return None
    match, = matches
    parsed = _arguments(code, match.end() - 1)
    if parsed:
        return code.count("\n", 0, match.start()) + 1, re.sub(r"\s+", "", code[match.end():parsed[0]])
    return None


def _slice_contract(read):
    helper = _function_body(read, _UTILITY, _HELPER)
    if helper is None or helper[1] != re.sub(r"\s+", "", _SLICE_OFFSETS_BODY):
        return None
    method = _function_body(read, _FRAME, _SLICE)
    if method is None or not all(expression in method[1] for expression in (
        "self.apply_columns(|s|s.slice(offset,length))", "slice_offsets(offset,length,self.height())",
    )):
        return None
    return {"method": f"{_FRAME}:{method[0]}", "bounds_helper": f"{_UTILITY}:{helper[0]}"}


def _local_frame(code, start, receiver):
    prefix = code[max(0, start - 2000):start]
    producer = re.compile(rf"\blet\s+mut\s+{receiver}\s*=\s*unsafe\s*\{{\s*"
                          r"DataFrame\s*::\s*new_unchecked_infer_height\s*\(")
    matches = list(producer.finditer(prefix))
    if len(matches) != 1:
        return False
    arguments = _arguments(prefix, matches[0].end() - 1)
    if arguments is None:
        return False
    close = re.match(r"\s*\}\s*;", prefix[arguments[0] + 1:])
    if close is None:
        return False
    remaining = prefix[arguments[0] + 1 + close.end():]
    depth = 0
    for brace in re.findall(r"[{}]", remaining):
        depth += 1 if brace == "{" else -1
        if depth < 0:
            return False
    return depth == 0 and re.search(rf"\b{receiver}\s*(?:=(?!=)|:)", remaining) is None


def _join_slice_is_usize(code, path, match, read):
    """Check the method receiver type through the local parameter and JoinArgs field."""
    owner = match["owner"]
    functions = list(_FUNCTION.finditer(code, 0, match.start()))
    if not functions:
        return False
    parameters = _arguments(code, functions[-1].end() - 1)
    local_args = path == f"{_JOIN}/mod.rs" and re.search(r"\bmod\s+args\s*;", code) and re.search(
        r"\bpub\s+use\s+args::\*\s*;", code,
    )
    type_path = r"(?:crate::frame::join::)?JoinArgs" if local_args else r"crate::frame::join::JoinArgs"
    if parameters is None or not any(
        re.fullmatch(rf"{owner}\s*:\s*{type_path}", argument) for argument in parameters[1]
    ):
        return False
    body = code[parameters[0]:match.start()]
    if re.search(rf"\blet\b[^;={{}}]*\b{owner}\b|\b{owner}\s*=(?!=)", body):
        return False
    declaration = _masked("".join(read("head", f"{_JOIN}/args.rs")))
    structs = list(_JOIN_ARGS.finditer(declaration))
    if len(structs) != 1:
        return False
    parsed = _arguments(declaration, structs[0].end() - 1)
    # The tuple's comma is balanced by the surrounding parentheses.
    return parsed is not None and any(_SLICE_FIELD.fullmatch(field) for field in parsed[1])


def _public_tail_trace(code, path, call, call_end, read):
    if path != f"{_JOIN}/mod.rs":
        return []
    enclosing = list(_FUNCTION.finditer(code, 0, call.start()))
    dispatch = re.search(r"\bJoinType::Inner\s*=>\s*left_df\._inner_join_from_series\(", code)
    if not enclosing or enclosing[-1][1] != "_inner_join_from_series" or dispatch is None:
        return []
    prefix = code[enclosing[-1].start():call.start()]
    guards = list(re.finditer(r"\bif\s+need_sort\s*\{", prefix))
    receiver = call["receiver"]
    if (len(guards) != 1 or not re.search(
            r"\blet\s+need_sort\s*=\s*\w+\.maintain_order\s*!=\s*MaintainOrderJoin::None\s*&&\s*!already_left_sorted\s*;",
            prefix,
    ) or not re.search(rf"\b{receiver}\s*\.\s*sort_in_place\s*\(", prefix[guards[0].end():])):
        return []
    opening = enclosing[-1].start() + guards[0].end() - 1
    sorted_branch = _arguments(code, opening)
    if sorted_branch is None or sorted_branch[0] < call_end:
        return []
    trace = []
    sources = {}
    for source_path, anchor, check in _PUBLIC_ROUTE:
        if source_path not in sources:
            sources[source_path] = _masked("".join(read("head", source_path)))
        source = sources[source_path]
        anchors = list(re.finditer(anchor, source))
        if len(anchors) != 1 or re.search(check, source) is None:
            return []
        trace.append({"path": source_path, "line": source.count("\n", 0, anchors[0].start()) + 1})
    trace.append({"path": path, "line": code.count("\n", 0, dispatch.start()) + 1})
    trace.append({"path": path, "line": code.count("\n", 0, opening) + 1})
    return trace


def _two_row_examples():
    def count(offset, length):
        start = offset + 2 if offset < 0 else offset
        return max(0, min(2, start + length)) - max(0, min(2, start))

    return [{"offset": offset, "length": length, "forwarded": min(length, 2),
             "rows_with_cap": count(offset, min(length, 2)), "rows_without_cap": count(offset, length)}
            for offset, length in ((-3, 3), (-6, 6), (-2, 2), (0, 6))]


class _LengthCap(NamedTuple):
    method: bool
    bindings: tuple[tuple[int, int], ...] = ()


def _forwarded_length(call, expression):
    length, receiver = call["length"], call["receiver"]
    height = rf"{receiver}\s*\.\s*height\s*\(\s*\)"
    function = r"(?:usize|::\s*(?:std|core)\s*::\s*cmp)\s*::\s*min"

    def cap(value):
        if re.fullmatch(rf"{function}\s*\(\s*{length}\s*,\s*{height}\s*,?\s*\)", value):
            return _LengthCap(False)
        if re.fullmatch(rf"{length}\s*\.\s*min\s*\(\s*{height}\s*,?\s*\)", value):
            return _LengthCap(True)
        return None

    bindings = {}
    reserved = {length, receiver, call["offset"], call["owner"]}
    binding_start = call.start("bindings")
    for binding in _BINDING.finditer(call["bindings"]):
        name, value = binding[1], binding[2].strip()
        if name in reserved or name in bindings:
            return None
        origin = bindings.get(value) or cap(value)
        if origin is None:
            return None
        bounds = binding_start + binding.start(), binding_start + binding.end(2)
        bindings[name] = _LengthCap(origin.method, (*origin.bindings, bounds))
    return bindings.get(expression) or cap(expression)


def _changed_line(code, changes, start, end):
    first = code.count("\n", 0, start) + 1
    last = code.count("\n", 0, end) + 1
    return next((line for line in range(first, last + 1) if changes.get(line) == "changed_line"), None)


def rust_slice_contract_observations(locations, read):
    """Derive fixed small examples when the changed call and bounds helper match."""
    observations = []
    contract = None
    for path, changes in locations.items():
        if not (path.startswith("crates/polars-ops/src/") and path.endswith(".rs")):
            continue
        code = _masked("".join(read("head", path)))
        if not re.search(r"\buse\s+polars_core::prelude::\*\s*;", code):
            continue
        for match in _CALL.finditer(code):
            call = _arguments(code, match.end("call") - 1)
            if call is None or len(call[1]) != 2 or call[1][0] != match["offset"] or not _SEMICOLON.match(code, call[0] + 1):
                continue
            cap = _forwarded_length(match, call[1][1])
            if cap is None:
                continue
            changed_call = _changed_line(code, changes, match.start("call"), call[0])
            changed_binding = next((line for start, end in cap.bindings
                                    if (line := _changed_line(code, changes, start, end)) is not None), None)
            if changed_call is None and changed_binding is None:
                continue
            if not _local_frame(code, match.start(), match["receiver"]):
                continue
            if cap.method and not _join_slice_is_usize(code, path, match, read):
                continue
            if contract is None:
                contract = _slice_contract(read)
                if contract is None:
                    return []
            slice_line = code.count("\n", 0, match.start("call")) + 1
            row = {"path": path, "line": slice_line if changed_call else changed_binding,
                   **contract, "height": 2, "examples": _two_row_examples()}
            if cap.bindings:
                row["slice_line"] = slice_line
                row["length_bindings"] = [
                    {"line": code.count("\n", 0, start) + 1, "source": " ".join(code[start:end].split())}
                    for start, end in cap.bindings
                ]
            if trace := _public_tail_trace(code, path, match, call[0] + 1, read):
                row["public_tail_route"] = trace
            observations.append(row)
            if len(observations) == 2:
                return observations
    return observations


def rust_slice_contract_guidance(rows):
    route = (
        "Pinned public route: in-memory slice pushdown can pass tail(n) as (-n,n) to an inner join. "
        "This failure needs sorting and n > joined height."
        if any("public_tail_route" in row for row in rows)
        else "Check when the sorting branch receives the pushed-down slice."
    )
    arithmetic = [{key: value for key, value in row.items() if key != "public_tail_route"} for row in rows]
    return (
        "Pinned Polars slice bounds arithmetic. The helper adds height to negative offsets and adds the "
        "forwarded length before clamping endpoints. The table fixes the sorted frame and offset and changes "
        "only the length cap. It includes offsets before row zero and an in-frame control. "
        + route + "\n" + json.dumps(arithmetic, separators=(",", ":"))
    )
