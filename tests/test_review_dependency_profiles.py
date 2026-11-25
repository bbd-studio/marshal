from marshal_core.review_dependency_profiles import (
    DependencyImportSpec, RequirementImportSpec, discover_dependency_imports, discover_requirement_imports,
)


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


def test_requirement_pin_bump_checks_an_unchanged_consumer_in_another_repository():
    patch = ("diff --git a/requirements.txt b/requirements.txt\n"
             "--- a/requirements.txt\n+++ b/requirements.txt\n"
             "@@ -1,2 +1,2 @@\n Client_Pkg==1.2\n-Provider==1.0\n+provider==2.0\n")
    trees = {
        "base": {"requirements.txt": "Client_Pkg==1.2\nProvider==1.0\n"},
        "head": {"requirements.txt": "Client_Pkg==1.2\nprovider==2.0\n"},
        "client": {"src/client/entry.py": "from dep.api import Required, Stable\n"},
        "provider-old": {"src/dep/api.py": "Required = 1\nStable = 2\n"},
        "provider-new": {"src/dep/api.py": "Stable = 2\n"},
    }
    spec = RequirementImportSpec.model_validate({
        "config_path": "requirements.txt", "dependency_repository": "org/provider", "package": "dep",
        "distribution": "Provider", "versions": {"1.0": "provider-old", "2.0": "provider-new"},
        "consumers": [{
            "distribution": "client-pkg", "repository": "org/client", "revisions": {"1.2": "client"},
            "paths": ["src/client/entry.py"],
        }],
    })

    def scan():
        return discover_requirement_imports(
            patch, "org/app", "base", "head", spec,
            tracked=lambda repo, rev: trees[rev], read=lambda repo, rev, file: trees[rev][file],
            resolve=lambda repo, revision: revision,
        )

    rows, excerpts = scan()
    row, = rows
    assert (row.version, row.compatible_version, row.member) == ("2.0", "1.0", "Required")
    assert (row.anchor_path, row.line) == ("requirements.txt", 2)
    assert (row.consumer.repository, row.consumer.path, row.consumer.line) == (
        "org/client", "src/client/entry.py", 1,
    )
    assert {item.revision for item in excerpts} == {"base", "head", "client", "provider-old", "provider-new"}
    trees["provider-new"] = {"src/dep/__init__.py": "VERSION = 2\n"}
    removed, _ = scan()
    missing_module, = removed
    assert missing_module.module == "dep.api" and missing_module.missing_module
    trees["provider-new"]["src/dep/api.abi3.so"] = ""
    assert scan() == ([], [])
    trees["provider-new"] = {"src/dep/api.py": "Stable = 2\n"}
    trees["head"]["requirements.txt"] += 'Provider==1.0; python_version < "3.10"\n'
    assert scan() == ([], [])
    trees["head"]["requirements.txt"] = "Client_Pkg==1.3\nprovider==2.0\n"
    assert scan() == ([], [])
