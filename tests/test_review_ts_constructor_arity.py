from marshal_core.review_ts_constructor_arity import constructor_arity_observations


def _reader(files):
    return lambda side, path: files.get(path, "").splitlines(keepends=True)


def test_arity_follows_aliased_type_script_module_and_optional_defaults():
    files = {
        "workspace/tsconfig.json": '''
        {
          // Local source aliases
          "compilerOptions": {"paths": {"~/*": ["./src/*", "./generated/*"],},},
        }
        ''',
        "workspace/test/thing.spec.ts": (
            "import { Thing as Service } from '~/thing.js';\n"
            "const failed = new Service('p');\n"
            "const fine = new Service('p', 1);\n"
        ),
        "workspace/src/thing.ts": (
            "export class Thing {\n"
            "  constructor(public label: string, private count: number, flag = true) {}\n"
            "}\n"
        ),
    }
    results = constructor_arity_observations(
        {"workspace/test/thing.spec.ts": {2: "changed_line", 3: "changed_line"}}, _reader(files),
    )
    assert results == [{
        "path": "workspace/test/thing.spec.ts", "line": 2, "call_line": 2, "constructor": "Service",
        "declaration_path": "workspace/src/thing.ts", "declaration_line": 2,
        "supplied_arguments": 1, "required_arguments": 2,
    }]


def test_arity_skips_spreads_overloads_and_shadowed_bindings():
    files = {
        "typedef.ts": (
            "export class Standard { constructor(name: string, id: number) {} }\n"
            "export class Overload { constructor(name: string);\n"
            "  constructor(name: string, id: number);\n"
            "  constructor(name: string, id?: number) {} }\n"
        ),
        "consumer.ts": (
            "import { Standard, Overload } from './typedef';\n"
            "const safe = new Standard(...parameters);\n"
            "const supported = new Overload('standard');\n"
        ),
        "other.ts": (
            "import { Standard as Tool } from './typedef';\n"
            "function changed(Tool: new () => {}) { return new Tool(); }\n"
        ),
    }
    assert constructor_arity_observations({
        "consumer.ts": {2: "changed_line", 3: "changed_line"},
        "other.ts": {2: "changed_line"},
    }, _reader(files)) == []


def test_arity_checks_the_retained_call_when_only_an_argument_is_deleted():
    files = {
        "producer.ts": (
            "export class Producer { constructor(name: string, flags: number) {} }\n"
            "const instance = new Producer(\n"
            "  'name',\n"
            ");\n"
        ),
    }
    rows = constructor_arity_observations({"producer.ts": {4: "context_line"}}, _reader(files),
                                          deletion_anchors={"producer.ts": {4}})
    assert len(rows) == 1
    assert rows[0]["anchor_kind"] == "deletion_anchor"
    assert rows[0]["call_line"] == 2
    assert rows[0]["required_arguments"] == 2
    assert rows[0]["supplied_arguments"] == 1
