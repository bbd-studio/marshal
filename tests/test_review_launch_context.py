from marshal_core.review_launch_context import LaunchCompatibilitySpec, discover_removed_flags


def test_launch_scan_uses_literal_arguments_in_the_selected_entrypoint():
    patch = ("diff --git a/app/cli.py b/app/cli.py\n--- a/app/cli.py\n+++ b/app/cli.py\n"
             "@@ -1,3 +1,2 @@\n def add(parser):\n-    parser.add_argument('--old')\n")
    before = """def add(parser):
    group = parser.add_argument_group("runtime")
    group.add_argument("--old")
    group.add_argument("--cache", action=argparse.BooleanOptionalAction)
    group.add_argument("--legacy")
    group = another_group()
    group.add_argument("--foreign")
"""
    after = before.split("    group.add_argument")[0] + '    group.add_argument("--legacy-extended")\n'
    trees = {
        ("org/provider", "base", "app/cli.py"): before,
        ("org/provider", "head", "app/cli.py"): after,
        ("org/deploy", "pin", "deploy.yml"): """containers:
  - command: [tool, serve]
    args: [--old, --no-cache, --legacy, --foreign]
  - command: [another]
    args: [--old]
""",
        ("org/deploy", "pin", "start.sh"): 'echo "tool serve --old"\nexec tool serve --old=one -- --no-cache\n',
        ("org/deploy", "pin", "args.go"): (
            '// args = append(args, "--old")\nargs = append(args, "--old", val("--cache"))\n'
        ),
    }
    spec = LaunchCompatibilitySpec.model_validate({
        "registry_path": "app/cli.py", "registry_function": "add",
        "launchers": [
            {"repository": "org/deploy", "revision": "pin", "path": "deploy.yml", "format": "yaml",
             "command": ["tool", "serve"]},
            {"repository": "org/deploy", "revision": "pin", "path": "start.sh", "format": "shell",
             "command": ["tool", "serve"]},
            {"repository": "org/deploy", "revision": "pin", "path": "args.go", "format": "go_append",
             "argv_variable": "args"},
        ],
    })
    findings, evidence = discover_removed_flags(
        patch, "org/provider", "base", "head", spec,
        read=lambda repo, rev, path: trees[repo, rev, path], resolve=lambda _, rev: rev,
    )
    assert [(row.caller_path, row.flag) for row in findings] == [
        ("deploy.yml", "--old"), ("deploy.yml", "--no-cache"),
        ("start.sh", "--old"), ("args.go", "--old"),
    ]
    assert all(row.paths == ["app/cli.py"] for row in evidence)
