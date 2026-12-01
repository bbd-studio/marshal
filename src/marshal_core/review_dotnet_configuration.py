"""Recognize pinned control flow in .NET configuration bindings."""

import re
from typing import NamedTuple


_JSON = "src/libraries/Microsoft.Extensions.Configuration.Json/src/JsonConfigurationFileParser.cs"
_BINDER = "src/libraries/Microsoft.Extensions.Configuration.Binder/src/ConfigurationBinder.cs"
_EMITTER = "src/libraries/Microsoft.Extensions.Configuration.Binder/gen/Emitter/CoreBindingHelpers.cs"
_GENERATED = ("src/libraries/Microsoft.Extensions.Configuration.Binder/tests/SourceGenerationTests/Baselines/"
              "netcoreapp/ConfigurationBinder/Version1/GetValue.generated.txt")
_TRIVIA = re.compile(r'//[^\n]*|/\*[\s\S]*?\*/|"""+[\s\S]*?"""+|@"(?:""|[^"])*"|"(?:\\.|[^"\\])*"|'
                     r"'(?:\\.|[^'\\])*'")
_BRACES = re.compile(r"[{}]")
_ARRAY_VISITOR = r"\bprivate\s+void\s+VisitArrayElement\(JsonElement\s+element\)\s*\{"
_EMPTY_MARKER = r"\bprivate\s+void\s+SetEmptyIfElementIsEmpty\(bool\s+isEmpty\)\s*\{"
_REFLECTION_BINDER = r"\bprivate\s+static\s+void\s+BindInstance\([^{}]{0,700}\)\s*\{"
_INTERFACE_PREDICATE = r"\bprivate\s+static\s+bool\s+IsImmutableArrayCompatibleInterface\(Type\s+type\)\s*\{"
_ENUMERABLE_PREDICATE = (
    r"\bprivate\s+static\s+bool\s+IsIEnumerableInterface\(Type\s+type\)\s*=>\s*type\.IsInterface\s*&&\s*"
    r"type\.IsConstructedGenericType\s*&&\s*type\.GetGenericTypeDefinition\(\)\s*==\s*typeof\(IEnumerable<>\);"
)
_INTERFACE_BODY = (
    "if(!type.IsInterface||!type.IsConstructedGenericType){returnfalse;}"
    "TypegenericTypeDefinition=type.GetGenericTypeDefinition();"
    "returngenericTypeDefinition==typeof(IEnumerable<>)"
    "||genericTypeDefinition==typeof(IReadOnlyCollection<>)"
    "||genericTypeDefinition==typeof(IReadOnlyList<>);"
)
_ALLOCATION = (
    r"\bif\s*\(\s*type\.IsArray\s*\|\|\s*(?P<predicate>IsImmutableArrayCompatibleInterface|IsIEnumerableInterface)"
    r"\(type\)\s*\)\s*\{\s*"
    r"bindingPoint\.TrySetValue\(configValue\s+is\s+null\s*\?\s*null\s*:\s*"
    r"(?P<call>Array\.CreateInstance\((?P<fixed>type\.IsArray\s*\?\s*)?type\.GetElementType\(\)!"
    r"(?(fixed)\s*:\s*type\.GetGenericArguments\(\)\[0\])\s*,\s*0\))\);\s*\}"
)


class _BinderPath(NamedTuple):
    allocation: tuple[int, int]
    predicate: tuple[int, int]
    repaired: bool
    enumerable_only: bool


def _masked(code):
    return _TRIVIA.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), code)


def _code(read, side, path):
    return _masked("".join(read(side, path)))


def _block_end(code, opening):
    depth = 0
    for brace in _BRACES.finditer(code, opening, min(len(code), opening + 16_000)):
        depth += 1 if brace[0] == "{" else -1
        if depth == 0:
            return brace.start()
    return None


def _body(code, expression):
    matches = list(re.finditer(expression, code))
    if len(matches) != 1:
        return None
    start = matches[0].end()
    end = _block_end(code, start - 1)
    return (start, end) if end is not None else None


def _else_body(code, first_branch, condition):
    if first_branch is None:
        return None
    suffix = rf"\s+{condition}" if condition else r"\s*"
    match = re.compile(r"\s*else" + suffix + r"\{").match(code, first_branch[1] + 1)
    if match is None:
        return None
    end = _block_end(code, match.end() - 1)
    return (match.end(), end) if end is not None else None


def _span(code, start, end):
    return code.count("\n", 0, start) + 1, code.count("\n", 0, end - 1) + 1


def _parser_edges(code):
    visitor = _body(code, _ARRAY_VISITOR)
    marker = _body(code, _EMPTY_MARKER)
    if visitor is None or marker is None or not re.search(
        r"case\s+JsonValueKind\.Array\s*:\s*VisitArrayElement\(value\);\s*break;", code,
    ):
        return None
    body = code[slice(*visitor)]
    if not re.search(r"\bint\s+index\s*=\s*0;[\s\S]*?element\.EnumerateArray\(\)[\s\S]*?index\+\+;", body):
        return None
    handoff = re.search(r"SetEmptyIfElementIsEmpty\(isEmpty:\s*index\s*==\s*0\);\s*$", body)
    write = re.fullmatch(r"\s*if\s*\(isEmpty\s*&&\s*_paths\.Count\s*>\s*0\)\s*\{\s*"
                         r"_data\[_paths\.Peek\(\)\]\s*=\s*string\.Empty;\s*\}\s*", code[slice(*marker)])
    if handoff is None or write is None:
        return None
    return [_span(code, visitor[0] + handoff.start(), visitor[0] + handoff.end()),
            _span(code, marker[0] + write.start(), marker[0] + write.end())]


def _binder_edges(code):
    instance = _body(code, _REFLECTION_BINDER)
    if instance is None:
        return None
    body = code[slice(*instance)]
    children = _body(body, r"\bif\s*\(config\.GetChildren\(\)\.Any\(\)\)\s*\{")
    leaf = _else_body(body, children, "")
    if leaf is None:
        return None
    scalar = _body(body, r"\bif\s*\(!string\.IsNullOrEmpty\(configValue\)\)\s*\{")
    empty = _else_body(body, scalar, "") or _else_body(
        body, scalar, r"if\s*\(!bindingPoint\.IsReadOnly\s*&&\s*bindingPoint\.Value\s+is\s+null\)\s*",
    )
    if empty is None or not (leaf[0] <= empty[0] < empty[1] < leaf[1]):
        return None
    nullable = r"\s*&&\s*bindingPoint\.Value\s+is\s+null"
    parent = _body(body, rf"\bif\s*\(isParentCollection(?:{nullable})?\)\s*\{{")
    unset = _else_body(body, parent,
                       rf"if\s*\(isConfigurationExist(?:{nullable})?\)\s*")
    if unset is None or not (empty[0] <= unset[0] < unset[1] < empty[1]):
        return None
    allocation = re.search(_ALLOCATION, body[slice(*unset)])
    if allocation is None or not re.search(r"configSection\.TryGetValue\(key:\s*null,\s*out\s+configValue\)", body[:leaf[0]]):
        return None
    enumerable_only = allocation["predicate"] == "IsIEnumerableInterface"
    repaired = allocation["fixed"] is not None
    if enumerable_only:
        predicate = re.search(_ENUMERABLE_PREDICATE, code)
        if predicate is None or not repaired:
            return None
        options = predicate.span()
        if not re.match(r"\s*else\s*\{\s*bindingPoint\.TrySetValue\(bindingPoint\.Value\);\s*\}",
                        body[unset[0] + allocation.end():unset[1]]):
            return None
    else:
        options = _body(code, _INTERFACE_PREDICATE)
        if options is None or re.sub(r"\s+", "", code[slice(*options)]) != _INTERFACE_BODY:
            return None
    start = instance[0] + unset[0]
    return _BinderPath(_span(code, start + allocation.start("call"), start + allocation.end("call")),
                       _span(code, *options), repaired, enumerable_only)


def dotnet_empty_array_observations(locations, read):
    """Pin the parser and binder branches before reporting an empty-array observation."""
    if not any(path in locations for path in (_BINDER, _JSON)):
        return []
    binder = _binder_edges(_code(read, "head", _BINDER))
    if binder is None:
        return []
    parser = _parser_edges(_code(read, "head", _JSON))
    if parser is None:
        return []
    for path, anchors in ((_BINDER, (binder.allocation, binder.predicate)), (_JSON, parser)):
        modified = locations.get(path, {})
        anchor = next((line for start, end in anchors for line in range(start, end + 1)
                       if modified.get(line) == "changed_line"), None)
        if anchor is None:
            continue
        original = _binder_edges(_code(read, "base", _BINDER))
        had_failure = original is not None and not original.repaired and _parser_edges(_code(read, "base", _JSON))
        if binder.repaired != bool(had_failure):
            return []
        return [{"path": path, "line": anchor, "parser": {"path": _JSON, "line": parser[0][0]},
                 "marker_helper_line": parser[1][0],
                 "allocation": {"path": _BINDER, "line": binder.allocation[0]},
                 "interface_predicate_line": binder.predicate[0],
                 "input": {"Items": []}, "target": "IEnumerable<int>", "marker": "",
                 "leaf_if_unset": ({"element_type": "System.Int32", "outcome": "empty array"} if binder.repaired
                                   else {"element_type": None, "outcome": "ArgumentNullException(elementType)"}),
                 "repair": binder.repaired, "enumerable_only": binder.enumerable_only}]
    return []


def dotnet_empty_array_guidance(rows):
    row, = rows
    if row["repair"]:
        other_interfaces = (
            "The matched IReadOnlyList<int> case threw before; the new predicate excludes it and leaves its unset property null."
            if row["enumerable_only"] else
            "IReadOnlyList<int> also takes the corrected generic-argument allocation."
        )
        return (
            'Pinned .NET reflection repair: for JSON {"Items":[]}, an unset writable IEnumerable<int> '
            "threw ArgumentNullException(elementType) before. GetGenericArguments()[0] now supplies Int32 "
            "and the property binds to an empty array. " + other_interfaces
        )
    return (
        'Pinned .NET reflection path: the defined head helper SetEmptyIfElementIsEmpty writes Items="" '
        'for JSON {"Items":[]} with no children. The unset leaf accepts IEnumerable<int>, '
        "IReadOnlyCollection<T>, and IReadOnlyList<T>. The checked interface predicate excludes IList<T>. "
        "Type.GetElementType() yields null; ! changes no runtime value, so Array.CreateInstance(null, 0) "
        "throws ArgumentNullException(elementType). "
        f"JsonConfigurationFileParser.cs:{row['parser']['line']} and "
        f"ConfigurationBinder.cs:{row['allocation']['line']}."
    )


_EMIT_VALUE = r"\bprivate\s+void\s+EmitGetValueCoreMethod\(\)\s*\{"
_EMIT_FIELD = (
    'EmitStartBlock($"if ({Identifier.TryGetConfigurationValue}({Identifier.section}, '
    '{Identifier.key}: null, out string? {Identifier.value}) && '
)
_EMIT_GUARDS = {
    '!string.IsNullOrEmpty({Identifier.value})': True,
    '{Identifier.value} is not null': False,
}
_VALUE_METHOD = (
    r"\bpublic\s+static\s+object\?\s+GetValueCore\(this\s+IConfiguration\s+configuration,"
    r"\s*Type\s+type,\s*string\s+key\)\s*\{"
)
_VALUE_GUARD = r"\bif\s*\(TryGetConfigurationValue\(section,\s*key:\s*null,\s*out\s+string\?\s+value\)\s*&&\s*"
_VALUE_SETUP = (
    r"\A\s*ArgumentNullException\.ThrowIfNull\(configuration\);\s*"
    r"IConfigurationSection\s+section\s*=\s*configuration\.GetSection\(key\);\s*(?=if\b)"
)
_VALUE_TYPES = (
    ("int", "ParseInt", "returnint.Parse(value,NumberStyles.Integer,CultureInfo.InvariantCulture);"),
    ("byte[]", "ParseByteArray", "returnConvert.FromBase64String(value);"),
)
_VALUE_DISPATCH = re.compile(r"(?:else)?if\(type==typeof\(([^(){}]+)\)\)\{return(\w+)\(value,section\.Path\);\}")
_CONVERSIONS = {
    "int": "ParseInt", "byte[]": "ParseByteArray", "bool?": "ParseBool",
    "global::System.Globalization.CultureInfo": "ParseSystemGlobalizationCultureInfo",
}
_REFLECTION_VALUE = (
    r"\bpublic\s+static\s+object\?\s+GetValue\([^{}]{0,360}\bobject\?\s+defaultValue\)\s*\{"
)
_REFLECTION_VALUE_BODY = (
    "ArgumentNullException.ThrowIfNull(configuration);ArgumentNullException.ThrowIfNull(type);"
    "IConfigurationSectionsection=configuration.GetSection(key);string?value=section.Value;"
    "if(value!=null){returnConvertValue(type,value,section.Path);}returndefaultValue;"
)


def _emitter_trace(raw):
    code = _masked(raw)
    method = _body(code, _EMIT_VALUE)
    if method is None:
        return None
    start, end = method
    for guard, skips_empty in _EMIT_GUARDS.items():
        text = f'{_EMIT_FIELD}{guard})");'
        index = raw.find(text, start, end)
        if index != -1 and code.startswith("EmitStartBlock(", index):
            return skips_empty, _span(raw, index, index + len(text))
    old_guard = re.compile(
        r'_writer\.WriteLine\(\$\$"""\s*if\s*\(\{\{Expression\.sectionValue\}\} is not string '
        r'\{\{Identifier\.value\}\}\)\s*\{\s*return null;\s*\}\s*"""\);',
    ).search(raw, start, end)
    if old_guard is not None and code.startswith("_writer.WriteLine(", old_guard.start()):
        return False, _span(raw, *old_guard.span())
    return None


def _generated_trace(code):
    method = _body(code, _VALUE_METHOD)
    if method is None:
        return None
    body = code[slice(*method)]
    setup = re.match(_VALUE_SETUP, body)
    if setup is None:
        return None
    body = body[setup.end():]
    skips_empty = True
    guard = _body(body, r"\A" + _VALUE_GUARD + r"!string\.IsNullOrEmpty\(value\)\)\s*\{")
    if guard is None:
        skips_empty = False
        guard = _body(body, r"\A" + _VALUE_GUARD + r"value\s+is\s+not\s+null\)\s*\{")
    if guard is not None:
        guarded = body[slice(*guard)]
        rest = body[guard[1] + 1:]
        if re.sub(r"\s+", "", rest) != "returnnull;":
            return None
    else:
        old = _body(body, r"\Aif\s*\(section\.Value\s+is\s+not\s+string\s+value\)\s*\{")
        if old is None or re.sub(r"\s+", "", body[slice(*old)]) != "returnnull;":
            return None
        guarded = body[old[1] + 1:]
        rest = guarded
    if not re.sub(r"\s+", "", rest).endswith("returnnull;"):
        return None
    dispatches = re.sub(r"\s+", "", guarded).removesuffix("returnnull;")
    cases = list(_VALUE_DISPATCH.finditer(dispatches))
    if not dispatches.startswith("if(") or "".join(case[0] for case in cases) != dispatches:
        return None
    if any(_CONVERSIONS.get(case[1]) != case[2] for case in cases):
        return None
    for dtype, conversion, expected in _VALUE_TYPES:
        dispatch = rf"\bif\s*\(type\s*==\s*typeof\({re.escape(dtype)}\)\)\s*\{{"
        rule = _body(guarded, dispatch)
        implementation = _body(code, rf"\bpublic\s+static\s+{re.escape(dtype)}\s+{conversion}\("
                                      r"string\s+value,\s*string\?\s+path\)\s*\{")
        if rule is None or implementation is None:
            return None
        if re.sub(r"\s+", "", guarded[slice(*rule)]) != f"return{conversion}(value,section.Path);":
            return None
        converter = re.sub(r"\s+", "", code[slice(*implementation)])
        if (not converter.startswith("try{" + expected + "}catch(Exceptionexception){thrownewInvalidOperationException(")
                or not converter.endswith(",exception);}")):
            return None
    compact = re.sub(r"\s+", "", code)
    wrapper = "BindingExtensions.GetValueCore(configuration,typeof(T),key)??"
    if not all(wrapper + default in compact for default in ("default(T)", "defaultValue")):
        return None
    return skips_empty


def dotnet_generated_empty_observations(locations, read):
    """Check that a changed emission rule agrees with both pinned generated baselines."""
    if _EMITTER not in locations:
        return []
    prior = _emitter_trace("".join(read("base", _EMITTER)))
    current = _emitter_trace("".join(read("head", _EMITTER)))
    if prior is None or current is None or prior[0] == current[0] or current[1] is None:
        return []
    start, end = current[1]
    line = next((n for n in range(start, end + 1) if locations[_EMITTER].get(n) == "changed_line"), None)
    if line is None or any(
        _generated_trace(_code(read, side, _GENERATED)) is not expected
        for side, expected in (("base", prior[0]), ("head", current[0]))
    ):
        return []
    normal = {"int": "InvalidOperationException", "byte_array": []}
    skipped = {"int": {"implicit_default": 0, "supplied_default_example": 23}, "byte_array": None}
    before, after = (normal, skipped) if current[0] else (skipped, normal)
    row = {"path": _EMITTER, "line": line, "generated_baseline": _GENERATED, "input": "",
           "before": before, "after": after, "skips_empty": current[0]}
    reflection = _code(read, "head", _BINDER)
    method = _body(reflection, _REFLECTION_VALUE)
    if method is not None and re.sub(r"\s+", "", reflection[slice(*method)]) == _REFLECTION_VALUE_BODY:
        row["reflection_reference"] = {"path": _BINDER, "line": _span(reflection, *method)[0]}
    return [row]


def dotnet_generated_empty_guidance(rows):
    return (
        'Pinned generated .NET GetValue path: an existing key with value "" now skips parsing and '
        "GetValueCore returns null. GetValue<int> previously threw InvalidOperationException; it now yields "
        "0 or the supplied default (e.g. 23). GetValue<byte[]> changes from a zero-length array to null. "
        "The checked nonempty inputs are unchanged."
    )


_SCALAR_BINDING = (
    r"\bif\s*\((?:configValue\s*!=\s*null|isConfigurationExist)\s*&&\s*"
    r"TryConvertValue\(type,\s*configValue,\s*section\?\.Path,\s*out\s+object\?\s+convertedValue,"
    r"\s*out\s+Exception\?\s+error\)\)\s*\{"
)
_CONVERSION_METHOD = r"\bprivate\s+static\s+bool\s+TryConvertValue\([^{}]{0,700}\)\s*\{"
_SCALAR_SUCCESS = "bindingPoint.TrySetValue(convertedValue);return;"
_ACCUMULATION = re.compile(
    r"if\(type==typeof\(byte\[\]\)&&bindingPoint\.Valueisbyte\[\](?P<existing>\w+)"
    r"&&(?P=existing)\.Length>0\)\{if\(convertedValueisbyte\[\](?P<incoming>\w+)"
    r"&&(?P=incoming)\.Length>0\)\{Array(?P<combined>\w+)=Array\.CreateInstance\("
    r"type\.GetElementType\(\)!,\s*(?P=existing)\.Length\+(?P=incoming)\.Length\);"
    r"Array\.Copy\((?P=existing),(?P=combined),(?P=existing)\.Length\);"
    r"Array\.Copy\((?P=incoming),0,(?P=combined),(?P=existing)\.Length,(?P=incoming)\.Length\);"
    r"bindingPoint\.TrySetValue\((?P=combined)\);\}return;\}"
)


def _byte_binding_state(code):
    instance = _body(code, _REFLECTION_BINDER)
    converter = _body(code, _CONVERSION_METHOD)
    if instance is None or converter is None:
        return None
    conversion = code[slice(*converter)]
    byte_branch = _body(conversion, r"\bif\s*\(type\s*==\s*typeof\(byte\[\]\)\)\s*\{")
    if byte_branch is None:
        return None
    byte_code = re.sub(r"\s+", "", conversion[slice(*byte_branch)])
    if not byte_code.startswith((
        "try{result=Convert.FromBase64String(value);}",
        "try{if(valueisnotnull){result=value==string.Empty?Array.Empty<byte>():Convert.FromBase64String(value);}}",
    )) or not byte_code.endswith("returntrue;"):
        return None
    body = code[slice(*instance)]
    scalar = _body(body, _SCALAR_BINDING)
    if scalar is None:
        return None
    checked = body[slice(*scalar)]
    compact = re.sub(r"\s+", "", checked)
    prelude = "if(error!=null){throwerror;}"
    if compact == prelude + _SCALAR_SUCCESS:
        return False, _span(code, instance[0] + scalar[0], instance[0] + scalar[1])
    if not compact.startswith(prelude) or not compact.endswith(_SCALAR_SUCCESS):
        return None
    if _ACCUMULATION.fullmatch(compact[len(prelude):-len(_SCALAR_SUCCESS)]) is None:
        return None
    branch = re.search(r"\bif\s*\(\s*type\s*==\s*typeof\s*\(\s*byte\s*\[\s*\]\s*\)", checked)
    setter = re.search(r"\bbindingPoint\s*\.\s*TrySetValue\s*\(\s*convertedValue\s*\)", checked)
    if branch is None or setter is None:
        return None
    start = instance[0] + scalar[0]
    return True, _span(code, start + branch.start(), start + setter.start())


def dotnet_byte_rebind_observations(locations, read):
    """Trace a newly introduced or removed byte-array append before scalar assignment."""
    if _BINDER not in locations:
        return []
    before = _byte_binding_state(_code(read, "base", _BINDER))
    after = _byte_binding_state(_code(read, "head", _BINDER))
    if before is None or after is None or before[0] == after[0]:
        return []
    appends, (start, end) = after
    line = next((n for n in range(start, end + 1) if locations[_BINDER].get(n) == "changed_line"), None)
    if appends and line is None:
        return []
    return [{"path": _BINDER, "line": line or start, "appends": appends,
             "input": {"Data": "AQID"}, "initial_bytes": [255],
             "second_bind": {"replace": [1, 2, 3], "append": [255, 1, 2, 3, 1, 2, 3]},
             "empty_input_with_append": {"initialized": [255], "unset": []},
             "missing_keeps_initial": True}]


def dotnet_byte_rebind_guidance(rows):
    return (
        'Pinned .NET reflection Bind control: binding {"Data":"AQID"} twice to a writable byte[] initially [255] '
        "used to yield [1,2,3] both times. The new append branch yields [255,1,2,3], then [255,1,2,3,1,2,3]. "
        'With Data="" it keeps nonempty existing bytes; an unset property gets []. A missing key keeps the '
        "initial bytes. Check callers that reuse the same object or expect scalar replacement."
    )
