from marshal_core.review_launch_values import HelmDurationSpec, discover_helm_duration_conflicts


def test_helm_requirement_compares_new_required_literal_with_pinned_duration_flag():
    path = "chart/templates/validate.yaml"
    patch = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1,2 @@\n"
    header = '{{- $grace := default "" (index $args "grace") | toString }}\n'
    old = '{{- if ne $grace "-1s" }}{{- fail "duration required" }}{{- end }}\n'
    head = '{{- if ne $grace "-1" }}{{- fail `literal }} inside diagnostic` }}{{- end }}\n'
    spec = HelmDurationSpec(
        template_path=path, consumer_path="options.go",
        consumer_repository="org/worker", consumer_revision="pin",
    )
    values = {
        ("org/chart", "old", path): header + old,
        ("org/chart", "new", path): header + head,
        ("org/worker", "pin", "options.go"): 'fs.DurationVar(&s.Grace, "grace", fallback, "duration")\n',
    }

    def scan():
        return discover_helm_duration_conflicts(
            patch, "org/chart", "old", "new", spec, read=lambda *key: values[key], resolve=lambda repo, rev: rev,
        )

    findings, excerpts = scan()
    match, = findings
    assert match.flag == "--grace" and match.value_requirement.value == "-1"
    assert match.value_requirement.consumer_line == 1
    assert [source.role for source in excerpts] == ["head", "dependency"]
    values["org/worker", "pin", "options.go"] = values["org/worker", "pin", "options.go"].replace(
        "DurationVar", "StringVar",
    )
    assert scan() == ([], [])
    values["org/chart", "new", path] = header + old
    assert scan() == ([], [])
