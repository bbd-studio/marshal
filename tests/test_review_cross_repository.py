"""Exercise the public Git review path with independent pinned consumer/provider trees."""

import json
import shutil
import subprocess

import pytest

import marshal_core.review_js_dependencies as js_dependencies
from marshal_core.review_git import review_git
from marshal_core.review_js_dependencies import _imports, _pin
from marshal_core.review_patch_units import file_sections


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def commit(repo, files):
    repo.mkdir(exist_ok=True)
    git(repo, "init", "-q")
    for path, code in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(code)
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "snapshot")
    return git(repo, "rev-parse", "HEAD")


class Capture:
    name = "offline"

    def __init__(self, limit=95000):
        self.requests = []
        self.limit = limit

    def complete(self, system, user, max_tokens):
        assert len(user) <= self.limit
        self.requests.append(json.loads(user))
        return '{"findings":[]}', {}


def padding():
    return {f"extra_{i}.py": "value = " + repr("x" * 300) + "\n" for i in range(30)}


def test_grouped_python_review_preserves_cross_repository_candidates(tmp_path):
    provider, app = tmp_path / "provider", tmp_path / "app"
    old = commit(provider, {"engine/api.py": "Stable = 1\n"})
    git(provider, "tag", "v1.0", old)
    new = commit(provider, {"engine/api.py": "Stable = 1\nFast = 2\n"})
    git(provider, "tag", "v2.0", new)
    base = commit(app, {"run.py": "from engine.api import Stable\n",
                        "build.yml": "engine:\n  cpu:\n    ref: v1.0\n  gpu:\n    ref: v2.0\n"})
    head = commit(app, {"run.py": "from engine.api import Stable, Fast\n", **padding()})
    whole = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={"engine": provider})
    model = Capture(5000)
    grouped = review_git(app, base, head, model, max_input_chars=5000, max_calls=20,
                         split_large_patch=True, dependency_sources={"engine": provider})
    assert grouped["versioned_import_candidates"] == whole["versioned_import_candidates"]
    assert grouped["cross_repository"]["candidate_count"] == grouped["cross_repository"]["candidates_sent"] == 1
    assert grouped["cross_repository"]["status"] == "checked"
    relevant = [row for row in model.requests if "run.py" in row["patch"]]
    assert len(relevant) == 1 and "Fast" in relevant[0]["related_source"] and old in relevant[0]["related_source"]
    for row in model.requests:
        if "run.py" not in row["patch"]:
            assert "Pinned dependency import candidates" not in row["related_source"]
    original = git(app, "diff", base, head, "--") + "\n"
    assert sorted(section for row in model.requests for section in file_sections(row["patch"])) == sorted(file_sections(original))
    assert len(model.requests) <= 20

    tight = review_git(app, base, head, Capture(1000), max_input_chars=1000, max_calls=40,
                       split_large_patch=True, dependency_sources={"engine": provider})
    assert tight["cross_repository"]["status"] == "partial"
    assert tight["cross_repository"]["candidate_count"] == 1
    assert tight["cross_repository"]["candidates_sent"] == 0
    assert tight["cross_repository"]["omitted_candidates"][0]["member"] == "Fast"
    assert tight["status"] == "degraded"


@pytest.fixture
def js_pair(tmp_path):
    pytest.importorskip("tree_sitter")
    pytest.importorskip("tree_sitter_typescript")
    pytest.importorskip("tree_sitter_javascript")
    provider, app = tmp_path / "provider", tmp_path / "app"
    package = "@lab/sdk"

    def release(version, body, **metadata):
        sha = commit(provider, {"package.json": json.dumps({"name": package, "version": version,
                                                            "exports": "./index.mjs", **metadata}),
                                "index.mjs": body})
        git(provider, "tag", "v" + version, sha)
        return sha

    old = release("1.0.0", "export const Stable = 1;\n")
    new = release("2.0.0", "export const Stable = 1;\nexport const Fast = 2;\n")
    return app, provider, package, old, new, release


def manifest(package, version):
    return json.dumps({"type": "module", "dependencies": {package: version}}, indent=2) + "\n"


def lockfile(package, spec, version, *, format=3):
    return json.dumps({"lockfileVersion": format, "packages": {
        "": {"dependencies": {package: spec}}, "node_modules/" + package: {"version": version},
    }}, indent=2) + "\n"


@pytest.mark.parametrize("lock_version", [None, 2, 3])
def test_new_js_import_checks_exact_selected_release_and_normal_control(js_pair, lock_version):
    app, provider, package, old, new, _ = js_pair
    spec = "^1.0.0" if lock_version else "1.0.0"
    files = {"package.json": manifest(package, spec), "run.ts": f'import {{ Stable }} from "{package}";\n'}
    if lock_version:
        files["package-lock.json"] = lockfile(package, spec, "1.0.0", format=lock_version)
    base = commit(app, files)
    head = commit(app, {"run.ts": f'import {{ Stable, Fast as Quick }} from "{package}";\n'})
    model = Capture()
    report = review_git(app, base, head, model, max_calls=1, dependency_sources={package: provider})
    candidate, = report["versioned_import_candidates"]
    assert (candidate["module"], candidate["member"], candidate["version"]) == (package, "Fast", "1.0.0")
    assert candidate["dependency_revision"] == old
    assert candidate["compatible_version"] == "2.0.0"
    assert candidate["present_members"] == ["Stable"]
    assert candidate["consumer"]["path"] == "run.ts"
    assert old in model.requests[0]["related_source"] and new in model.requests[0]["related_source"]
    assert report["cross_repository"]["status"] == "checked"
    fixed = commit(app, {"package.json": manifest(package, "2.0.0"), **({
        "package-lock.json": lockfile(package, "2.0.0", "2.0.0", format=lock_version),
    } if lock_version else {})})
    control = review_git(app, head, fixed, Capture(), max_calls=1, dependency_sources={package: provider})
    assert not control.get("versioned_import_candidates")
    assert control["cross_repository"]["status"] == "checked"


def test_js_pin_upgrade_checks_unchanged_consumers_and_grouped_entry(js_pair):
    app, provider, package, old, _, release = js_pair
    release("3.0.0", "export const Other = 3;\n")
    base = commit(app, {"package.json": manifest(package, "1.0.0"),
                        "run.ts": f'import {{ Stable }} from "{package}";\nconsole.log(Stable);\n'})
    head = commit(app, {"package.json": manifest(package, "3.0.0"), **padding()})
    whole = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    model = Capture(5500)
    grouped = review_git(app, base, head, model, max_calls=20, max_input_chars=5500,
                         split_large_patch=True, dependency_sources={package: provider})
    assert grouped["versioned_import_candidates"] == whole["versioned_import_candidates"]
    candidate, = whole["versioned_import_candidates"]
    assert candidate["anchor_path"] == "package.json" and candidate["consumer"]["path"] == "run.ts"
    assert candidate["compatible_version"] == "1.0.0"
    assert old in next(row["related_source"] for row in model.requests if "package.json" in row["patch"])
    fixed = commit(app, {"package.json": manifest(package, "1.0.0"),
                         **{path: code.replace("x", "y") for path, code in padding().items()}})
    control = review_git(app, head, fixed, Capture(5500), max_calls=20, max_input_chars=5500,
                         split_large_patch=True, dependency_sources={package: provider})
    assert control["status"] == "complete" and len(control["units"]) > 1
    assert not control.get("versioned_import_candidates")
    assert control["cross_repository"]["status"] == "checked"


def test_yarn_only_pin_change_uses_the_owning_workspace_and_unchanged_import(js_pair):
    app, provider, package, older, _, _ = js_pair
    workspace = "packages/consumer"
    manifest_path = f"{workspace}/package.json"
    consumer = f"{workspace}/run.ts"

    def yarn_lock(version):
        return f'''__metadata:
  version: 10
"@lab/app@workspace:{workspace}":
  resolution: "@lab/app@workspace:{workspace}"
  dependencies:
    "{package}": "npm:*"
"{package}@npm:*, {package}@npm:~{version}":
  version: {version}
  resolution: "{package}@npm:{version}"
'''

    base = commit(app, {
        manifest_path: json.dumps({"name": "@lab/app", "dependencies": {package: "*"}}),
        consumer: f'import {{ Fast }} from "{package}";\n',
        "yarn.lock": yarn_lock("2.0.0"),
    })
    head = commit(app, {"yarn.lock": yarn_lock("1.0.0")})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    candidate, = report["versioned_import_candidates"]
    assert candidate["anchor_path"] == "yarn.lock"
    assert candidate["consumer"]["path"] == consumer
    assert candidate["member"] == "Fast" and candidate["dependency_revision"] == older
    fixed = commit(app, {"yarn.lock": yarn_lock("2.0.0")})
    comparison = review_git(app, head, fixed, Capture(), max_calls=1, dependency_sources={package: provider})
    assert not comparison.get("versioned_import_candidates")
    assert comparison["cross_repository"]["status"] == "checked"


@pytest.mark.parametrize(("change_consumer", "other_importers"), [(False, False), (True, False), (True, True)])
def test_large_lockfile_review_prioritizes_relevant_consumers(js_pair, monkeypatch, change_consumer, other_importers):
    app, provider, package, older, _, _ = js_pair
    consumer = "z_consumer.ts"
    stable = f'import {{ Stable }} from "{package}";\n'
    fast = f'import {{ Fast }} from "{package}";\n'
    padding = stable if other_importers else "export const value = 1;\n"
    if other_importers:
        monkeypatch.setattr(js_dependencies, "MAX_CONSUMER_FILES", 4)
    base = commit(app, {
        **{f"a_{index:03}.ts": padding for index in range(205)},
        "package.json": manifest(package, "*"),
        "package-lock.json": lockfile(package, "*", "2.0.0"),
        consumer: stable if change_consumer else fast,
    })
    edits = {"package-lock.json": lockfile(package, "*", "1.0.0")}
    if change_consumer:
        edits[consumer] = fast
    head = commit(app, edits)
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    candidate, = report["versioned_import_candidates"]
    assert candidate["consumer"]["path"] == consumer
    assert candidate["anchor_path"] == (consumer if change_consumer else "package-lock.json")
    assert candidate["member"] == "Fast" and candidate["dependency_revision"] == older
    expected_coverage = "partial" if other_importers else "checked"
    assert report["cross_repository"]["status"] == expected_coverage
    fixed = commit(app, {"package-lock.json": lockfile(package, "*", "2.0.0")})
    control = review_git(app, head, fixed, Capture(), max_calls=1, dependency_sources={package: provider})
    assert not control.get("versioned_import_candidates")
    assert control["cross_repository"]["status"] == expected_coverage


@pytest.mark.parametrize("invalid", ["workspace", "alias", "duplicate"])
def test_yarn_pin_rejects_unresolved_or_ambiguous_registry_evidence(invalid):
    manifest = "packages/consumer/package.json"
    path = "packages/consumer/run.ts"
    lock = '''__metadata:
  version: 8
"@lab/app@workspace:packages/consumer":
  resolution: "@lab/app@workspace:packages/consumer"
  dependencies:
    "@lab/sdk": "npm:^1.0.0"
"@lab/sdk@npm:^1.0.0":
  version: 1.0.0
  resolution: "@lab/sdk@npm:1.0.0"
'''
    if invalid == "workspace":
        lock = lock.replace('    "@lab/sdk": "npm:^1.0.0"', '    "@lab/sdk": "npm:^2.0.0"')
    elif invalid == "alias":
        lock = lock.replace('  resolution: "@lab/sdk@npm:1.0.0"', '  resolution: "@lab/other@npm:1.0.0"')
    else:
        lock += lock[lock.index('"@lab/sdk@npm:^1.0.0":'):]
    files = {manifest: json.dumps({"name": "@lab/app", "dependencies": {"@lab/sdk": "^1.0.0"}}),
             "yarn.lock": lock, path: ""}
    with pytest.raises(ValueError, match="Yarn lock"):
        _pin(path, "@lab/sdk", set(files), files.__getitem__)


def test_nested_lock_change_does_not_spend_the_scan_on_other_packages(js_pair, monkeypatch):
    app, provider, package, older, _, _ = js_pair
    monkeypatch.setattr(js_dependencies, "MAX_CONSUMER_FILES", 4)
    source = f'import {{ Fast }} from "{package}";\n'
    base = commit(app, {
        **{f"a_other/consumer_{index}.ts": source for index in range(5)},
        "a_other/package.json": manifest(package, "2.0.0"),
        "z_app/run.ts": source,
        "z_app/package.json": manifest(package, "*"),
        "z_app/package-lock.json": lockfile(package, "*", "2.0.0"),
    })
    head = commit(app, {"z_app/package-lock.json": lockfile(package, "*", "1.0.0")})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    candidate, = report["versioned_import_candidates"]
    assert candidate["consumer"]["path"] == "z_app/run.ts"
    assert candidate["dependency_revision"] == older
    assert report["cross_repository"]["status"] == "checked"


@pytest.mark.parametrize("problem", ["range", "pnpm", "missing_tag", "conditional", "checkout_identity", "out_of_sync"])
def test_unverifiable_js_dependencies_report_coverage_gaps(js_pair, problem):
    app, provider, package, _, _, release = js_pair
    files = {"package.json": manifest(package, "1.0.0"), "run.ts": f'import {{ Stable }} from "{package}";\n'}
    if problem == "range":
        files["package.json"] = manifest(package, "^1.0.0")
    elif problem == "pnpm":
        files["pnpm-lock.yaml"] = "lockfileVersion: '9.0'\n"
    elif problem == "missing_tag":
        files["package.json"] = manifest(package, "9.0.0")
    elif problem == "conditional":
        release("4.0.0", "export const Stable = 1;\n", exports={"browser": "./index.mjs", "default": "./other.mjs"})
        files["package.json"] = manifest(package, "4.0.0")
    elif problem == "checkout_identity":
        release("5.0.0", "export const Stable = 1;\n", name="other-package")
        files["package.json"] = manifest(package, "5.0.0")
    elif problem == "out_of_sync":
        files["package-lock.json"] = lockfile(package, "2.0.0", "2.0.0")
    base = commit(app, files)
    head = commit(app, {"run.ts": f'import {{ Stable, Fast }} from "{package}";\n'})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    assert not report.get("versioned_import_candidates")
    assert report["cross_repository"]["status"] == "partial"
    assert report["status"] == "degraded"
    assert any(row["status"] == "unavailable" for row in report["cross_repository"]["checks"])


def test_npm_lock_resolution_uses_nearest_workspace_installation():
    package = "@lab/sdk"
    files = {
        "packages/web/package.json": manifest(package, "^1.0.0"),
        "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {
            "packages/web": {"dependencies": {package: "^1.0.0"}},
            "node_modules/" + package: {"version": "2.0.0"},
            "packages/web/node_modules/" + package: {"version": "1.0.0"},
        }}),
    }
    version, path, _ = _pin("packages/web/src/main.ts", package, set(files), files.__getitem__)
    assert (version, path) == ("1.0.0", "package-lock.json")


def test_js_parser_ignores_comments_templates_and_type_only_imports(js_pair):
    _, _, package, *_ = js_pair
    code = f'''// import {{ Fake }} from "{package}";
const text = `import {{ Fake }} from "{package}";`;
import type {{ Type }} from "{package}";
import {{ type Type, Stable as Renamed }} from "{package}";
'''
    assert _imports("run.ts", code, package) == [(package, "Stable", 4)]


def test_persistent_missing_import_is_not_attributed_to_dependency_upgrade(js_pair):
    app, provider, package, _, _, release = js_pair
    release("3.0.0", "export const Stable = 3;\n")
    base = commit(app, {"package.json": manifest(package, "1.0.0"),
                        "run.ts": f'import {{ Fast }} from "{package}";\n'})
    head = commit(app, {"package.json": manifest(package, "3.0.0")})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    assert not report.get("versioned_import_candidates")
    assert report["cross_repository"]["status"] == "checked"


def test_lock_only_upgrade_checks_unchanged_consumer(js_pair):
    app, provider, package, _, _, release = js_pair
    release("1.1.0", "export const Other = 2;\n")
    base = commit(app, {"package.json": manifest(package, "^1.0.0"),
                        "package-lock.json": lockfile(package, "^1.0.0", "1.0.0"),
                        "run.ts": f'import {{ Stable }} from "{package}";\n'})
    head = commit(app, {"package-lock.json": lockfile(package, "^1.0.0", "1.1.0")})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    candidate, = report["versioned_import_candidates"]
    assert candidate["anchor_path"] == "package-lock.json" and candidate["member"] == "Stable"
    assert candidate["version"] == "1.1.0" and candidate["compatible_version"] == "1.0.0"


def test_lockfile_version_outside_declared_range_is_not_treated_as_deployed(js_pair):
    app, provider, package, *_ = js_pair
    base = commit(app, {"package.json": manifest(package, "^1.0.0"),
                        "package-lock.json": lockfile(package, "^1.0.0", "2.0.0"),
                        "run.ts": f'import {{ Stable }} from "{package}";\n'})
    head = commit(app, {"run.ts": f'import {{ Stable, Fast }} from "{package}";\n'})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    assert report["cross_repository"]["status"] == "partial"
    assert "does not satisfy" in report["cross_repository"]["checks"][0]["reason"]
    assert not report.get("versioned_import_candidates")


def test_multiline_import_module_change_is_anchored_to_the_changed_source_line(js_pair):
    app, provider, package, *_ = js_pair
    before = 'import {\n  Fast,\n} from "other-package";\n'
    after = before.replace("other-package", package)
    base = commit(app, {"package.json": manifest(package, "1.0.0"), "run.ts": before})
    head = commit(app, {"run.ts": after})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    candidate, = report["versioned_import_candidates"]
    assert candidate["line"] == 3 and candidate["consumer"]["line"] == 2


@pytest.mark.parametrize("form", ["named", "star"])
def test_dependency_reexports_are_resolved_with_pinned_source_evidence(js_pair, form):
    app, provider, package, _, _, _ = js_pair
    export = 'export { Stable } from "./values.mjs";\n' if form == "named" else 'export * from "./values.mjs";\n'
    for version, values in [("4.0.0", "export const Stable = 4;\n"),
                            ("5.0.0", "export const Stable = 5;\nexport const Fast = 1;\n")]:
        revision = commit(provider, {"package.json": json.dumps({"name": package, "version": version,
                                                                 "exports": "./index.mjs"}),
                                     "index.mjs": export if form == "star" or version == "4.0.0" else
                                     'export { Stable, Fast } from "./values.mjs";\n', "values.mjs": values})
        git(provider, "tag", "v" + version, revision)
    base = commit(app, {"package.json": manifest(package, "4.0.0"),
                        "run.ts": f'import {{ Stable }} from "{package}";\n'})
    head = commit(app, {"run.ts": f'import {{ Stable, Fast }} from "{package}";\n'})
    capture = Capture()
    report = review_git(app, base, head, capture, max_calls=1, dependency_sources={package: provider})
    candidate, = report["versioned_import_candidates"]
    assert candidate["member"] == "Fast" and candidate["compatible_version"] == "5.0.0"
    assert "values.mjs" in capture.requests[0]["related_source"]


def test_npm_import_condition_selects_esm_runtime_and_not_types_or_require(js_pair):
    app, provider, package, _, _, release = js_pair
    release("4.0.0", "export const Stable = 1;\n", exports={
        "types": "./not-present.d.ts", "import": "./index.mjs", "require": "./not-present.cjs",
    })
    base = commit(app, {"package.json": manifest(package, "4.0.0"),
                        "run.ts": f'import {{ Stable }} from "{package}";\n'})
    head = commit(app, {"run.ts": f'import {{ Stable, Fast }} from "{package}";\n'})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    candidate, = report["versioned_import_candidates"]
    assert candidate["member"] == "Fast" and candidate["profile"] == "npm-node-esm"


def test_dependency_parser_unavailable_is_a_coverage_gap(js_pair, monkeypatch):
    import marshal_core.review_js_dependencies as js

    app, provider, package, *_ = js_pair
    base = commit(app, {"package.json": manifest(package, "1.0.0"), "run.ts": "export const value = 1;\n"})
    head = commit(app, {"run.ts": f'import {{ Fast }} from "{package}";\n'})

    def unavailable(*args):
        raise ValueError("install Marshal's javascript extra for JS/TS dependency checks")

    monkeypatch.setattr(js, "_tree", unavailable)
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    assert report["status"] == "degraded" and report["cross_repository"]["status"] == "partial"
    assert "javascript extra" in report["cross_repository"]["checks"][0]["reason"]


def test_js_dependency_source_lookup_reads_scoped_package_release(js_pair):
    app, provider, package, old, _, _ = js_pair
    base = commit(app, {"run.ts": "export const value = 1;\n"})
    head = commit(app, {"run.ts": "export const value = 2;\n"})

    class Search(Capture):
        def complete(self, system, user, max_tokens):
            self.requests.append(json.loads(user))
            if len(self.requests) == 1:
                return json.dumps({"requests": [{"kind": "dependency_search", "package": package,
                                                 "ref": "1.0.0", "term": "Stable"}]}), {}
            assert old in user and "export const Stable" in user
            return '{"findings":[]}', {}

    report = review_git(app, base, head, Search(), max_calls=2, dependency_sources={package: provider})
    assert report["investigation"]["source_count"] == 1


@pytest.mark.skipif(shutil.which("node") is None, reason="Node runtime is required for the independent ESM control")
def test_missing_export_fixture_matches_real_node_linking_failure(js_pair, tmp_path):
    _, provider, _, old, new, _ = js_pair
    outcomes = []
    for revision in (old, new):
        entry = tmp_path / (revision + ".mjs")
        entry.write_text(git(provider, "show", revision + ":index.mjs"))
        result = subprocess.run([shutil.which("node"), "--input-type=module", "-e",
                                 f'import {{ Fast }} from {json.dumps(entry.as_uri())}; console.log(Fast);'],
                                capture_output=True, text=True, timeout=10)
        outcomes.append(result)
    assert outcomes[0].returncode != 0 and "does not provide an export named" in outcomes[0].stderr
    assert outcomes[1].returncode == 0 and outcomes[1].stdout.strip() == "2"
