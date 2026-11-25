from marshal_core.review_dependency_profiles import DependencyImportSpec, discover_dependency_imports


def test_new_required_import_is_checked_against_each_build_pin():
    patch = ("diff --git a/run.py b/run.py\n--- a/run.py\n+++ b/run.py\n"
             "@@ -1 +1,4 @@\n-from dep.legacy import Feature\n+from dep.api import (\n"
             "+    Common,\n+    Feature,\n+)\n")
    trees = {
        "base": {"run.py": "from dep.legacy import Feature\n"},
        "head": {
            "run.py": "from dep.api import (\n    Common,\n    Feature,\n)\n",
            "build.yaml": "profiles:\n  cpu:\n    pin: old\n  gpu:\n    pin: new\n",
        },
        "older": {"src/dep/api.py": "Common = object()\n"},
        "newer": {"src/dep/api.py": "Common = object()\nFeature = object()\n"},
    }
    spec = DependencyImportSpec.model_validate({
        "config_path": "build.yaml", "dependency_repository": "org/dep", "package": "dep",
        "versions": {"old": "older", "new": "newer"},
        "profiles": {
            "cpu": {"version_path": ["profiles", "cpu", "pin"]},
            "gpu": {"version_path": ["profiles", "gpu", "pin"]},
        },
    })

    def scan():
        return discover_dependency_imports(
            patch, "org/app", "base", "head", spec,
            tracked=lambda repo, rev: trees[rev], read=lambda repo, rev, file: trees[rev][file],
            resolve=lambda repo, revision: revision,
        )

    rows, excerpts = scan()
    row, = rows
    assert (row.profile, row.version, row.compatible_version, row.config_line) == ("cpu", "old", "new", 3)
    assert (row.anchor_path, row.line, row.module, row.member) == ("run.py", 3, "dep.api", "Feature")
    assert {source.revision for source in excerpts} == {"head", "older", "newer"}

    trees["base"]["run.py"] = "from dep.legacy import (\n    Common,\n    Feature,\n)\n"
    patch = patch.replace("@@ -1 +1,4 @@\n-from dep.legacy import Feature", "@@ -1,4 +1,4 @@\n-from dep.legacy import (")
    patch = patch.replace("+    Common,\n+    Feature,\n+)", "     Common,\n     Feature,\n )")
    row, = scan()[0]
    assert (row.line, row.member) == (1, "Feature")

    trees["older"]["src/dep/api.py"] += "def __getattr__(name): return object()\n"
    assert scan() == ([], [])
    trees["older"]["src/dep/api.py"] = "Common = object()\n"
    trees["head"]["run.py"] = (
        "try:\n    from dep.api import Feature\nexcept ImportError:\n    from dep.legacy import Feature\n"
    )
    assert scan() == ([], [])
