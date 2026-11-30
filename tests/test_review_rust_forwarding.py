from marshal_core.review_rust_forwarding import rust_forwarding_observations


def test_rust_forwarding_requires_exact_reversed_same_type_positions():
    sources = {
        "labels.rs": "impl Axis {\nfn new(x: Option<String>, y: Option<String>) -> Self { todo!() }\n}",
        "export.rs": "fn export() {\n"
        "    Axis::new(args.y.map(|s| s.into()), args.x);\n"
        "    Axis::new(args.x, args.y);\n"
        "    /* /* nested */ Axis::new(args.y, args.x); */\n"
        '    let ignored = r#"Axis::new(args.y, args.x)"#;\n'
        "}",
    }
    locations = {"export.rs": dict.fromkeys(range(2, 6), "changed_line")}

    def read(_, path):
        return sources[path].splitlines(keepends=True)

    rows = rust_forwarding_observations(locations, read, lambda _: ["labels.rs"])
    assert rows == [{
        "path": "export.rs", "line": 2, "constructor": "Axis::new",
        "definition": {"path": "labels.rs", "line": 2},
        "pairs": [{"positions": [1, 2], "parameters": ["x", "y"], "passed": ["y", "x"]}],
    }]
    sources["second.rs"] = sources["labels.rs"]
    assert rust_forwarding_observations(locations, read, lambda _: ["labels.rs", "second.rs"]) == []


def test_rust_forwarding_carries_defaults_only_from_its_constructor():
    sources = {
        "labels.rs": (
            "impl Axis {\n"
            "fn new(x: Option<String>, y: Option<String>) -> Self {\n"
            'let _ = "opaque: opaque.unwrap_or_else(|| text())";\n'
            'Self { x: x.unwrap_or_else(|| "east".into()), y: y.unwrap_or(fallback()) }\n'
            "}\n"
            "fn alternate() { Other { x: x.unwrap_or_else(fake) }; }\n"
            "}"
        ),
        "view.rs": "fn view() { Axis::new(y, x); }",
    }
    (row,) = rust_forwarding_observations(
        {"view.rs": {1: "changed_line"}},
        lambda _, path: sources[path].splitlines(keepends=True),
        lambda _: ["labels.rs"],
    )
    assert row["default_expressions"] == {
        "x": {"line": 4, "source": 'x: x.unwrap_or_else(|| "east".into())'},
        "y": {"line": 4, "source": "y: y.unwrap_or(fallback())"},
    }
