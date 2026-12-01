"""Exercise the public Git review path with independent pinned consumer/provider trees."""

from base64 import b64encode
from hashlib import sha256, sha512
from io import BytesIO
import json
import shutil
import subprocess
import tarfile

import pytest

from marshal_core import cli
import marshal_core.review_js_dependencies as js_dependencies
from marshal_core.review_git import review_git
from marshal_core.review_js_dependencies import _exports, _imports, _pin
from marshal_core.review_patch_locations import patch_locations
from marshal_core.review_patch_units import file_sections
from marshal_core.review_value_fixtures import ValueFixtureSet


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


@pytest.mark.parametrize("filename", ["package-lock.json", "yarn.lock"])
def test_lockfile_candidate_cites_its_own_version_line(js_pair, filename):
    app, provider, package, older, _, _ = js_pair
    padding = {f"node_modules/other-{i}": {"version": "1.0.0"} for i in range(8)}

    def snapshot(other, selected):
        if filename == "package-lock.json":
            packages = {
                "": {"dependencies": {package: "*"}}, "node_modules/aux": {"version": other},
                **padding, f"node_modules/{package}": {"version": selected},
            }
            return json.dumps({"lockfileVersion": 3, "packages": packages}, indent=2) + "\n"
        entries = "".join(f'"other-{i}@npm:*":\n  version: 1.0.0\n' for i in range(len(padding)))
        return (
            f'__metadata:\n  version: 10\n"@lab/app@workspace:.":\n  resolution: "@lab/app@workspace:."\n'
            f'  dependencies:\n    "{package}": "npm:*"\n"aux@npm:*":\n  version: {other}\n'
            f'{entries}"{package}@npm:*":\n  version: {selected}\n  resolution: "{package}@npm:{selected}"\n'
        )

    base = commit(app, {
        "package.json": json.dumps({"name": "@lab/app", "dependencies": {package: "*"}}),
        "run.ts": f'import {{ Fast }} from "{package}";\n',
        filename: snapshot("1.0.0", "2.0.0"),
    })
    new_lock = snapshot("2.0.0", "1.0.0")
    head = commit(app, {filename: new_lock})
    result = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    candidate, = result["versioned_import_candidates"]
    marker = f'"node_modules/{package}"' if filename == "package-lock.json" else f'"{package}@npm:*"'
    expected = next(i + 1 for i, line in enumerate(new_lock.splitlines(), 1) if marker in line)
    assert candidate["dependency_revision"] == older
    assert candidate["anchor_path"] == candidate["config_path"] == filename
    assert candidate["line"] == candidate["config_line"] == expected


def test_grouped_lockfile_routes_candidate_and_sources_to_its_anchor_hunk(js_pair):
    app, provider, package, _, _, _ = js_pair
    filename = "package-lock.json"

    def snapshot(flag, version):
        entries = {"": {"dependencies": {package: "*"}}}
        for group in range(3):
            entries[f"node_modules/aux-{group}"] = {"version": "2.0.0", "description": flag * 900}
            entries.update({f"node_modules/other-{group}-{i}": {"version": "1.0.0"} for i in range(6)})
        entries[f"node_modules/{package}"] = {"version": version}
        return json.dumps({"lockfileVersion": 3, "packages": entries}, indent=2) + "\n"

    base = commit(app, {
        "package.json": manifest(package, "*"),
        filename: snapshot("x", "2.0.0"),
        "run.ts": f'import {{ Fast }} from "{package}";\n',
    })
    head = commit(app, {filename: snapshot("y", "1.0.0")})
    model = Capture(5000)
    result = review_git(app, base, head, model, max_calls=15, max_input_chars=5000,
                        split_large_patch=True, dependency_sources={package: provider})
    candidate, = result["versioned_import_candidates"]
    assert result["cross_repository"]["candidates_sent"] == 1
    assert len(model.requests) > 1
    matched = 0
    for request in model.requests:
        has_anchor = candidate["line"] in patch_locations(request["patch"]).get(filename, {})
        context = request["related_source"]
        assert ("Pinned dependency import candidates" in context) is has_anchor
        assert ("Pinned dependency source" in context) is has_anchor
        assert ("Pinned head source" in context) is has_anchor
        assert ("Pinned npm dependency range checks" in context) is has_anchor
        matched += has_anchor
    assert matched == 1


def test_grouped_dependency_preflight_can_trim_large_fixture_controls(js_pair):
    app, provider, package, _, _, _ = js_pair
    lock = "package-lock.json"
    base = commit(app, {"package.json": manifest(package, "*"), lock: lockfile(package, "*", "2.0.0"),
                        "run.mjs": f'import {{ Fast }} from "{package}";\n'})
    head = commit(app, {lock: lockfile(package, "*", "1.0.0")})
    patch = git(app, "diff", base, head) + "\n"
    large = {"status": "observed", "value": "x" * 6000}
    small = {"status": "observed", "value": True}

    def fixture(name, outcome):
        return {
            "input": name, "paths": [lock],
            "check": {"id": name, "title": name, "base": outcome, "head": outcome, "expected": outcome["value"]},
        }

    fixtures = ValueFixtureSet(
        patch_sha256=sha256(patch.encode()).hexdigest(), base_revision=base, head_revision=head,
        definition_sha256="d" * 64, fixtures=[fixture("large control", large), fixture("small control", small)],
    )
    model = Capture(5500)
    report = review_git(app, base, head, model, max_calls=1, max_input_chars=5500, split_large_patch=True,
                        dependency_sources={package: provider}, value_fixtures=fixtures)
    coverage = report["cross_repository"]
    assert coverage["status"] == "checked" and coverage["candidates_sent"] == 1
    request, = model.requests
    assert request["patch"] == patch
    assert "Pinned dependency import candidates" in request["related_source"]
    assert '"input": "small control"' in request["related_source"]
    assert "large control" not in request["related_source"]
    unit, = report["observations"]["units"]
    assert unit["omitted_check_ids"] == ["large control"]
    assert {row["check_id"] for row in report["verified_controls"]} == {"large control", "small control"}


def test_grouped_dependency_preflight_compacts_excerpts_to_keep_a_regression(js_pair):
    app, provider, package, _, _, release = js_pair
    padding = "// " + "documented " * 185 + "\n"
    release("3.0.0", padding + "export const Slow = 9;\n")
    release("4.0.0", padding + "export const Fast = 9;\n")
    lock = "package-lock.json"
    base = commit(app, {
        "package.json": manifest(package, "*"), lock: lockfile(package, "*", "4.0.0"),
        "run.mjs": f'import {{ Fast }} from "{package}";\nconsole.log(Fast);\n',
        "unit.mjs": "console.log(Number(process.argv[2]) * 1000);\n",
    })
    head = commit(app, {lock: lockfile(package, "*", "3.0.0"), "unit.mjs": "console.log(Number(process.argv[2]));\n"})
    patch = git(app, "diff", base, head) + "\n"

    def measurement(name, path, base_value, head_value):
        return {
            "input": {"case": name}, "paths": [path],
            "check": {"id": name, "title": name, "expected": base_value,
                      "base": {"status": "observed", "value": base_value},
                      "head": {"status": "observed", "value": head_value}},
        }

    fixtures = ValueFixtureSet(
        patch_sha256=sha256(patch.encode()).hexdigest(), base_revision=base, head_revision=head,
        definition_sha256="d" * 64,
        fixtures=[measurement("list", lock, "x" * 6000, "x" * 6000),
                  measurement("milliseconds", "unit.mjs", 5000, 5)],
    )
    for limit, expect_compaction in ((6400, True), (7500, False)):
        model = Capture(limit)
        report = review_git(app, base, head, model, max_calls=1, max_input_chars=limit, split_large_patch=True,
                            dependency_sources={package: provider}, value_fixtures=fixtures)
        coverage = report["cross_repository"]
        assert coverage["status"] == "checked" and coverage["candidates_sent"] == 1
        assert bool(coverage.get("compacted_candidates")) is expect_compaction
        request, = model.requests
        assert request["patch"] == patch
        assert "Pinned dependency import candidates" in request["related_source"]
        assert ("Pinned dependency source" not in request["related_source"]) is expect_compaction
        unit, = report["observations"]["units"]
        assert unit["check_ids"] == ["milliseconds"]
        assert unit["omitted_check_ids"] == ["list"]


@pytest.mark.parametrize(("limit", "grouped", "shared_line"), [
    (5500, True, False), (26000, False, False), (5500, True, True),
])
def test_shared_lockfile_keeps_the_dependency_evidence_that_fits(js_pair, limit, grouped, shared_line):
    app, _, _, _, _, _ = js_pair
    small, large = "@lab/small", "@lab/large"
    sources = {small: app.parent / "small", large: app.parent / "large"}
    for name, repo in sources.items():
        padding = "// " + "a" * 5000 + "\n" if name == large else ""
        for version, export in (("1.0.0", "Stable"), ("2.0.0", "Fast")):
            revision = commit(repo, {
                "package.json": json.dumps({"name": name, "version": version, "exports": "./index.mjs"}),
                "index.mjs": padding + f"export const {export} = 1;\n",
            })
            git(repo, "tag", "v" + version, revision)

    def lock(flag, version):
        entries = {"": {"dependencies": {name: "*" for name in sources}}}
        for group in range(4):
            entries[f"node_modules/aux-{group}"] = {"version": "2.0.0", "description": flag * 900}
            entries.update({f"node_modules/other-{group}-{i}": {"version": "1.0.0"} for i in range(8)})
            if not shared_line and group in (1, 3):
                entries[f"node_modules/{small if group == 1 else large}"] = {"version": version}
        if shared_line:
            entries.update({f"node_modules/{name}": {"version": version} for name in sources})
        text = json.dumps({"lockfileVersion": 3, "packages": entries}, indent=2) + "\n"
        if not shared_line:
            return text
        start = text.index(f'    "node_modules/{small}"')
        end = text.rindex("\n  }")
        return text[:start] + text[start:end].replace("\n", "") + text[end:]

    base = commit(app, {
        "package.json": json.dumps({"dependencies": {name: "*" for name in sources}}),
        "first.ts": f'import {{ Fast }} from "{small}";\n',
        "second.ts": f'import {{ Fast }} from "{large}";\n',
        "package-lock.json": lock("x", "2.0.0"),
    })
    head = commit(app, {"package-lock.json": lock("y", "1.0.0")})
    model = Capture(limit)
    report = review_git(app, base, head, model, max_calls=15 if grouped else 1, max_input_chars=limit,
                        split_large_patch=grouped, dependency_sources=sources)
    coverage = report["cross_repository"]
    assert coverage["candidate_count"] == coverage["candidates_sent"] == 2
    assert coverage["status"] == "checked" and not coverage["omitted_candidates"]
    compacted = {row["dependency"]: row for row in coverage["compacted_candidates"]}
    assert large in compacted
    for dependency, details in compacted.items():
        assert details["members"] == ["Fast"]
        assert {row["path"] for row in details["omitted_excerpts"]} == {"package.json", "index.mjs"}
        for excerpt in details["omitted_excerpts"]:
            content = subprocess.check_output(
                ["git", "-C", str(sources[dependency]), "show", f"{excerpt['revision']}:{excerpt['path']}"],
            )
            assert excerpt["start_line"] == 1 and excerpt["sha256"] == sha256(content).hexdigest()
    assert {row["dependency_repository"] for row in report["versioned_import_candidates"]} == {small, large}
    contexts = "\n".join(request["related_source"] for request in model.requests)
    for dependency in sources:
        assert (f"Pinned dependency source {dependency}@" in contexts) is (dependency not in compacted)
        assert f'"dependency_repository": "{dependency}"' in contexts
    fixed = commit(app, {"package-lock.json": lock("y", "2.0.0")})
    control = review_git(app, head, fixed, Capture(limit), max_calls=1, max_input_chars=limit,
                         dependency_sources=sources)
    assert control["cross_repository"]["status"] == "checked"
    assert control["cross_repository"]["candidate_count"] == 0


def test_grouped_review_compacts_an_earlier_dependency_before_omitting_a_later_one(js_pair):
    app, _, _, _, _, _ = js_pair
    providers = {f"@lab/{name}": app.parent / name for name in ("alpha", "zeta")}
    for package, provider in providers.items():
        comment = "// " + "documented " * 200 + "\n" if package.endswith("alpha") else ""
        for version, member in (("1.0.0", "Slow"), ("2.0.0", "Fast")):
            release = commit(provider, {
                "package.json": json.dumps({"name": package, "version": version, "exports": "./index.mjs"}),
                "index.mjs": comment + f"export const {member} = 9;\n",
            })
            git(provider, "tag", "v" + version, release)
    requirements = {name: "*" for name in providers}
    lock = "package-lock.json"

    def lock_snapshot(version):
        return json.dumps({"lockfileVersion": 3, "packages": {
            "": {"dependencies": requirements},
            **{f"node_modules/{name}": {"version": version} for name in providers},
        }}, indent=2) + "\n"

    base = commit(app, {
        "package.json": json.dumps({"dependencies": requirements}), lock: lock_snapshot("2.0.0"),
        "alpha.mjs": 'import { Fast } from "@lab/alpha";\nconsole.log(Fast);\n',
        "zeta.mjs": 'import { Fast } from "@lab/zeta";\nconsole.log(Fast);\n',
    })
    head = commit(app, {lock: lock_snapshot("1.0.0")})
    patch = git(app, "diff", base, head) + "\n"
    large = {"status": "observed", "value": "x" * 9500}
    fixtures = ValueFixtureSet(
        patch_sha256=sha256(patch.encode()).hexdigest(), base_revision=base, head_revision=head,
        definition_sha256="d" * 64, fixtures=[{
            "input": "display labels", "paths": [lock],
            "check": {"id": "labels", "title": "display labels", "base": large, "head": large, "expected": large["value"]},
        }],
    )
    for limit, expected_compacted in ((6800, {"@lab/alpha"}), (11000, set())):
        model = Capture(limit)
        result = review_git(app, base, head, model, max_calls=1, max_input_chars=limit, split_large_patch=True,
                            dependency_sources=providers, value_fixtures=fixtures)
        coverage = result["cross_repository"]
        assert coverage["status"] == "checked"
        assert coverage["candidate_count"] == coverage["candidates_sent"] == 2
        assert {row["dependency"] for row in coverage.get("compacted_candidates", [])} == expected_compacted
        request, = model.requests
        assert request["patch"] == patch
        for name in providers:
            assert f'"dependency_repository": "{name}"' in request["related_source"]
            assert (f"Pinned dependency source {name}@" in request["related_source"]) is (name not in expected_compacted)


def test_removed_nested_install_cites_the_selected_head_fallback_pin(js_pair):
    app, provider, package, older, _, _ = js_pair
    workspace = "packages/consumer"
    root_install = f"node_modules/{package}"
    nested_install = f"{workspace}/{root_install}"

    def snapshot(nested):
        packages = {
            "": {}, workspace: {"dependencies": {package: "*"}},
            root_install: {"version": "1.0.0"},
            **{f"node_modules/other-{i}": {"version": "1.0.0"} for i in range(8)},
        }
        if nested:
            packages[nested_install] = {"version": "2.0.0"}
        return json.dumps({"lockfileVersion": 3, "packages": packages}, indent=2) + "\n"

    base = commit(app, {
        f"{workspace}/package.json": manifest(package, "*"),
        f"{workspace}/run.ts": f'import {{ Fast }} from "{package}";\n',
        "package-lock.json": snapshot(True),
    })
    new_lock = snapshot(False)
    head = commit(app, {"package-lock.json": new_lock})
    result = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    candidate, = result["versioned_import_candidates"]
    expected = next(i + 1 for i, line in enumerate(new_lock.splitlines(), 1) if f'"{root_install}"' in line)
    assert candidate["dependency_revision"] == older
    assert candidate["anchor_path"] == "package-lock.json"
    assert candidate["line"] == candidate["config_line"] == expected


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
    pin = _pin("packages/web/src/main.ts", package, set(files), files.__getitem__)
    assert (pin.version, pin.path) == ("1.0.0", "package-lock.json")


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


@pytest.mark.parametrize(("declaration", "compatible"), [("*", True), ("^1.0.0", False)])
def test_lockfile_change_reports_the_actual_manifest_range(js_pair, declaration, compatible):
    app, provider, package, *_ = js_pair
    lock = "package-lock.json"
    workspace = "packages/web"
    manifest_path = f"{workspace}/package.json"
    key = f"{workspace}/node_modules/{package}"

    def snapshot(version):
        return json.dumps({"lockfileVersion": 3, "packages": {
            "": {"dependencies": {package: "2.0.0"}}, workspace: {"dependencies": {package: declaration}},
            f"node_modules/{package}": {"version": "2.0.0"}, key: {"version": version},
        }}, indent=2) + "\n"

    before = commit(app, {
        "package.json": manifest(package, "2.0.0"), manifest_path: manifest(package, declaration),
        f"{workspace}/run.mjs": f'import {{ Stable }} from "{package}";\n', lock: snapshot("1.0.0"),
    })
    after = commit(app, {lock: snapshot("2.0.0")})
    model = Capture()
    report = review_git(app, before, after, model, max_calls=1, dependency_sources={package: provider})
    unit, = report["npm_lock_constraint_units"]
    fact, = unit["observations"]
    assert (fact["manifest_path"], fact["declaration"], fact["version"], fact["satisfies"]) == (
        manifest_path, declaration, "2.0.0", compatible,
    )
    assert fact["installed_key"] == key and fact["lockfile"] == lock
    lock_source = snapshot("2.0.0").splitlines()
    assert '"version": "2.0.0"' in lock_source[fact["line"] - 1]
    assert '"declaration": ' + json.dumps(declaration) in model.requests[0]["related_source"]
    assert not report.get("versioned_import_candidates")


@pytest.mark.parametrize(("declaration", "expected"), [("^2.0.0", True), ("~1.0.0", False)])
def test_manifest_only_range_change_checks_stale_npm_importer(js_pair, declaration, expected):
    app, provider, package, *_ = js_pair
    lock = "package-lock.json"
    base = commit(app, {"package.json": manifest(package, "*"), lock: lockfile(package, "*", "2.0.0"),
                        "run.mjs": f'import {{ Fast }} from "{package}";\n'})
    head = commit(app, {"package.json": manifest(package, declaration)})
    model = Capture()
    report = review_git(app, base, head, model, max_calls=1, dependency_sources={package: provider})
    assert report["cross_repository"]["status"] == ("checked" if expected else "partial")
    unit, = report["npm_lock_constraint_units"]
    fact, = unit["observations"]
    assert fact["lockfile"] == lock and fact["version"] == "2.0.0"
    assert fact["declaration"] == declaration and fact["lock_importer_declaration"] == "*"
    assert fact["anchor_path"] == "package.json" and fact["anchor_line"] == fact["manifest_line"]
    assert fact["satisfies"] is expected and not report.get("versioned_import_candidates")
    request, = model.requests
    assert "package-lock.json" not in request["patch"]
    assert "Pinned npm dependency range checks" in request["related_source"]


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


@pytest.mark.parametrize(("source_size", "reexport"), [(13000, False), (13000, True), (256001, False)])
def test_js_export_analysis_uses_source_limit_independently_of_prompt_budget(js_pair, source_size, reexport):
    app, provider, package, _, _, _ = js_pair
    for version, size in (("3.0.0", source_size), ("4.0.0", 13000)):
        exports = "// " + "x" * size + "\nexport const Stable = 1;\n"
        if version == "4.0.0":
            exports += "export const Fast = 2;\n"
        files = {
            "package.json": json.dumps({"name": package, "version": version, "exports": "./index.mjs"}),
            "index.mjs": exports,
        }
        if reexport:
            files["symbols.mjs"] = exports
            files["index.mjs"] = (
                'export * from "./symbols.mjs";\nexport { Stable as PublicAlias } from "./symbols.mjs";\n'
            )
        revision = commit(provider, files)
        git(provider, "tag", "v" + version, revision)
    base = commit(app, {"package.json": manifest(package, "4.0.0"),
                        "run.ts": f'import {{ Fast }} from "{package}";\n'})
    head = commit(app, {"package.json": manifest(package, "3.0.0")})
    model = Capture(12000)
    opts = {"max_calls": 1, "max_input_chars": 12000, "dependency_sources": {package: provider}}
    result = review_git(app, base, head, model, **opts)
    coverage = result["cross_repository"]
    if source_size > 256000:
        assert coverage["status"] == "partial" and coverage["candidate_count"] == 0
        assert any("dependency source exceeds size limit" in row.get("reason", "") for row in coverage["checks"])
        return
    assert coverage["status"] == "checked"
    candidate, = result["versioned_import_candidates"]
    assert candidate["member"] == "Fast" and candidate["version"] == "3.0.0"
    compacted, = coverage["compacted_candidates"]
    assert compacted["members"] == ["Fast"]
    assert ("symbols.mjs" if reexport else "index.mjs") in {row["path"] for row in compacted["omitted_excerpts"]}
    assert f'"dependency_repository": "{package}"' in model.requests[0]["related_source"]
    assert "x" * 13000 not in model.requests[0]["related_source"]
    repair = review_git(app, head, base, Capture(12000), **opts)
    assert repair["cross_repository"]["status"] == "checked"
    assert repair["cross_repository"]["candidate_count"] == 0


def test_local_export_bindings_include_imports_destructuring_and_hoisted_var(js_pair):
    code = '''
import Default, { original as imported } from "./dependency.mjs";
import * as ns from "./dependency.mjs";
export { Default, imported, ns, label, nested, loopBinding, Later };
const { prop: label = 2 } = {};
if (true) { var nested = 3; }
for (var loopBinding of []) {}
export default function Later() {}
'''
    assert set(_exports("index.mjs", code)) == {
        "Default", "imported", "ns", "label", "nested", "loopBinding", "Later", "default",
    }
    with pytest.raises(ValueError, match="binding hidden is missing"):
        _exports("index.mjs", "function outside() { var hidden = 1; }\nexport { hidden };")
    with pytest.raises(ValueError, match="binding hidden is missing"):
        _exports("index.mjs", "class Example { static { var hidden = 1; } }\nexport { hidden };")


@pytest.mark.parametrize("reexport", [False, True])
def test_unbound_local_export_blocks_even_a_declared_import(js_pair, reexport):
    app, provider, package, old, _, _ = js_pair
    broken_module = "symbols.mjs" if reexport else "index.mjs"
    files = {
        "package.json": json.dumps({"name": package, "version": "3.0.0", "exports": "./index.mjs"}),
        broken_module: "export const Stable = 1;\nexport { Absent as Unused };\n",
    }
    if reexport:
        files["index.mjs"] = 'export { Stable } from "./symbols.mjs";\n'
    revision = commit(provider, files)
    git(provider, "tag", "v3.0.0", revision)
    base = commit(app, {"package.json": manifest(package, "1.0.0"),
                        "run.ts": f'import {{ Stable }} from "{package}";\n'})
    head = commit(app, {"package.json": manifest(package, "3.0.0")})
    model = Capture()
    options = {"max_calls": 1, "dependency_sources": {package: provider}}
    result = review_git(app, base, head, model, **options)
    candidate, = result["versioned_import_candidates"]
    assert candidate["member"] == "Stable"
    assert candidate["export_binding_failure"] == {
        "path": broken_module, "line": 2, "binding": "Absent", "exported_name": "Unused",
    }
    assert not candidate.get("present_members")
    assert old in model.requests[0]["related_source"]
    assert "module cannot link" in model.requests[0]["related_source"]
    repaired = review_git(app, head, base, Capture(), **options)
    assert repaired["cross_repository"]["status"] == "checked"
    assert repaired["cross_repository"]["candidate_count"] == 0


@pytest.mark.parametrize("quoted", [False, True])
def test_missing_transitive_reexport_blocks_an_unrelated_declared_import(js_pair, quoted):
    app, provider, package, _, _, _ = js_pair
    requested = '"impl-name"' if quoted else "Impl"
    exported = "'impl-name'" if quoted else "Impl"
    for version, child in (
        ("3.0.0", f"const Value = 4;\nexport {{ Value as {exported} }};\n"),
        ("4.0.0", "export const Replacement = 4;\n"),
        ("5.0.0", None),
    ):
        files = {
            "package.json": json.dumps({"name": package, "version": version, "exports": "./index.mjs"}),
            "index.mjs": 'export * from "./bridge.mjs";\nexport const Stable = 1;\n',
            "bridge.mjs": f'export {{ {requested} as Fast }} from "./symbols.mjs";\n',
        }
        if child is not None:
            files["symbols.mjs"] = child
        else:
            # The checkout retains files from earlier snapshots, so use a new missing path.
            files["bridge.mjs"] = files["bridge.mjs"].replace("symbols.mjs", "absent.mjs")
        revision = commit(provider, files)
        git(provider, "tag", "v" + version, revision)
    base = commit(app, {"package.json": manifest(package, "3.0.0"),
                        "run.ts": f'import {{ Stable, Fast }} from "{package}";\n'})
    affected = commit(app, {"package.json": manifest(package, "4.0.0")})
    absent = commit(app, {"package.json": manifest(package, "5.0.0")})
    model = Capture()
    options = {"max_calls": 1, "dependency_sources": {package: provider}}
    result = review_git(app, base, affected, model, **options)
    candidate, = result["versioned_import_candidates"]
    assert candidate["member"] == "Stable"
    assert candidate["export_binding_failure"] == {
        "path": "bridge.mjs", "target_path": "symbols.mjs", "line": 1,
        "binding": "impl-name" if quoted else "Impl", "exported_name": "Fast",
    }
    assert "re-export names a member absent" in model.requests[0]["related_source"]
    repaired = review_git(app, affected, base, Capture(), **options)
    assert not repaired.get("versioned_import_candidates") and repaired["cross_repository"]["status"] == "checked"
    missing = review_git(app, base, absent, Capture(), **options)
    failure, = missing["versioned_import_candidates"]
    assert failure["module_path_failure"] == {"path": "bridge.mjs", "line": 1, "target_path": "absent.mjs"}
    assert not failure.get("export_binding_failure")


def test_present_reexport_target_with_unreadable_blob_remains_a_coverage_gap(js_pair, monkeypatch):
    app, provider, package, _, _, _ = js_pair
    revision = commit(provider, {
        "package.json": json.dumps({"name": package, "version": "3.0.0", "exports": "./index.mjs"}),
        "index.mjs": 'export { Fast } from "./symbols.mjs";\n',
        "symbols.mjs": "export const Fast = 1;\n",
    })
    git(provider, "tag", "v3.0.0", revision)
    assert git(provider, "ls-tree", "--name-only", revision, "--", "symbols.mjs") == "symbols.mjs"
    baseline = commit(app, {"package.json": manifest(package, "2.0.0"),
                            "run.ts": f'import {{ Fast }} from "{package}";\n'})
    head = commit(app, {"package.json": manifest(package, "3.0.0")})
    original_git = js_dependencies._git

    def unavailable_blob(checkout, *args, **kwargs):
        if checkout == provider and args == ("show", f"{revision}:symbols.mjs"):
            raise ValueError("pinned Git source objects are missing")
        return original_git(checkout, *args, **kwargs)

    monkeypatch.setattr(js_dependencies, "_git", unavailable_blob)
    result = review_git(app, baseline, head, Capture(), max_calls=1, dependency_sources={package: provider})
    assert not result.get("versioned_import_candidates")
    assert result["cross_repository"]["status"] == "partial"
    assert any("source objects are missing" in row.get("reason", "") for row in result["cross_repository"]["checks"])


def test_relative_reexport_under_symlink_is_not_reported_as_absent(js_pair):
    app, provider, package, _, _, _ = js_pair
    try:
        (provider / "linked").symlink_to("physical", target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    revision = commit(provider, {
        "package.json": json.dumps({"name": package, "version": "3.0.0", "exports": "./index.mjs"}),
        "index.mjs": 'export { Fast } from "./linked/api.mjs";\n',
        "physical/api.mjs": "export const Fast = 1;\n",
    })
    git(provider, "tag", "v3.0.0", revision)
    base = commit(app, {"package.json": manifest(package, "2.0.0"),
                        "run.ts": f'import {{ Fast }} from "{package}";\n'})
    head = commit(app, {"package.json": manifest(package, "3.0.0")})
    result = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    assert not result.get("versioned_import_candidates")
    assert result["cross_repository"]["status"] == "partial"
    assert any("non-directory entry" in row.get("reason", "") for row in result["cross_repository"]["checks"])


@pytest.mark.parametrize(("side_effect", "via_reexport"), [(True, False), (False, True)])
def test_missing_static_relative_import_blocks_module_startup(js_pair, side_effect, via_reexport):
    app, provider, package, _, _, _ = js_pair
    importer = "implementation.mjs" if via_reexport else "index.mjs"
    for version, target in (("3.0.0", "setup.mjs"), ("4.0.0", "absent.mjs"), ("5.0.0", None)):
        if target is not None:
            prefix = f'import "./{target}";\n' if side_effect else f'import {{ Ready }} from "./{target}";\n'
        else:
            prefix = 'export const later = () => import("./absent.mjs");\n'
        files = {
            "package.json": json.dumps({"name": package, "version": version, "exports": "./index.mjs"}),
            importer: prefix + "export const Fast = 1;\n",
            "setup.mjs": "export const Ready = true;\n",
        }
        if via_reexport:
            files["index.mjs"] = 'export { Fast } from "./implementation.mjs";\n'
        revision = commit(provider, files)
        git(provider, "tag", "v" + version, revision)

    base = commit(app, {"package.json": manifest(package, "3.0.0"),
                        "run.ts": f'import {{ Fast }} from "{package}";\n'})
    affected = commit(app, {"package.json": manifest(package, "4.0.0")})
    deferred = commit(app, {"package.json": manifest(package, "5.0.0")})
    options = {"max_calls": 1, "dependency_sources": {package: provider}}
    result = review_git(app, base, affected, Capture(), **options)
    candidate, = result["versioned_import_candidates"]
    assert candidate["module_path_failure"] == {
        "path": importer, "line": 1, "target_path": "absent.mjs", "reference": "import",
    }
    assert candidate["member"] == "Fast" and not candidate.get("export_binding_failure")
    for start, finish in ((affected, base), (base, deferred)):
        control = review_git(app, start, finish, Capture(), **options)
        assert control["cross_repository"]["status"] == "checked"
        assert control["cross_repository"]["candidate_count"] == 0


@pytest.mark.parametrize("default_import", [False, True])
def test_static_import_binding_uses_esm_exports_without_rejecting_import_cycles(js_pair, default_import):
    app, provider, package, _, _, _ = js_pair
    clause = "Local" if default_import else "{ Ready as Local }"
    working = "export default 7;\n" if default_import else "export const Ready = 7;\n"
    cycle = 'import { Marker } from "./index.mjs";\n'
    for version, filename, source in (
        ("3.0.0", "setup.mjs", cycle + working),
        ("4.0.0", "setup.mjs", cycle + "export const Replacement = 7;\n"),
        ("5.0.0", "setup.js", "exports.Ready = 7;\n"),
    ):
        revision = commit(provider, {
            "package.json": json.dumps({"name": package, "version": version, "exports": "./index.mjs"}),
            "index.mjs": f'import {clause} from "./{filename}";\nexport const Marker = 8;\nexport const Fast = Local;\n',
            filename: source,
        })
        git(provider, "tag", "v" + version, revision)
    base = commit(app, {"package.json": manifest(package, "3.0.0"),
                        "run.ts": f'import {{ Fast }} from "{package}";\n'})
    broken = commit(app, {"package.json": manifest(package, "4.0.0")})
    commonjs = commit(app, {"package.json": manifest(package, "5.0.0")})
    model = Capture()
    opts = {"max_calls": 1, "dependency_sources": {package: provider}}
    affected = review_git(app, base, broken, model, **opts)
    candidate, = affected["versioned_import_candidates"]
    assert candidate["member"] == "Fast"
    assert candidate["import_binding_failure"] == {
        "path": "index.mjs", "line": 1, "target_path": "setup.mjs",
        "binding": "default" if default_import else "Ready", "local_name": "Local",
    }
    assert "internal static import names a member absent" in model.requests[0]["related_source"]
    for start, finish in ((broken, base), (base, commonjs)):
        control = review_git(app, start, finish, Capture(), **opts)
        assert control["cross_repository"]["status"] == "checked"
        assert control["cross_repository"]["candidate_count"] == 0


def test_import_graph_limit_does_not_hide_a_verified_missing_entry_export(js_pair):
    app, provider, package, _, _, _ = js_pair
    revision = commit(provider, {
        "package.json": json.dumps({"name": package, "version": "3.0.0", "exports": "./index.mjs"}),
        "index.mjs": "".join(f'import {{ Value as Value{i} }} from "./part{i}.mjs";\n' for i in range(13))
        + "export const Stable = 1;\n",
        **{f"part{i}.mjs": "export const Value = 1;\n" for i in range(13)},
    })
    git(provider, "tag", "v3.0.0", revision)
    base = commit(app, {"package.json": manifest(package, "2.0.0"),
                        "run.ts": f'import {{ Fast }} from "{package}";\n'})
    head = commit(app, {"package.json": manifest(package, "3.0.0")})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    assert report["cross_repository"]["status"] == "partial"
    assert any("oversized module graph" in row.get("reason", "") for row in report["cross_repository"]["checks"])
    candidate, = report["versioned_import_candidates"]
    assert candidate["member"] == "Fast" and candidate["version"] == "3.0.0"
    assert not candidate.get("import_binding_failure")


@pytest.mark.parametrize("internal_reference", [False, True])
def test_star_exports_distinguish_same_binding_conflict_and_explicit_override(js_pair, internal_reference):
    app, provider, package, _, _, _ = js_pair
    facade = "facade.mjs" if internal_reference else "index.mjs"
    for version, right, override in (
        ("3.0.0", 'import { Original as Alias } from "./origin.mjs";\nexport { Alias as Fast };\n', ""),
        ("4.0.0", "export const Fast = 8;\n", ""),
        ("5.0.0", "export const Fast = 8;\n", 'export { Fast } from "./left.mjs";\n'),
    ):
        files = {
            "package.json": json.dumps({"name": package, "version": version, "exports": "./index.mjs"}),
            facade: 'export * from "./left.mjs";\nexport * from "./right.mjs";\n' + override
            + "export const Stable = 1;\n",
            "left.mjs": 'export { Original as Fast } from "./origin.mjs";\n',
            "right.mjs": right,
            "origin.mjs": "export const Original = 7;\n",
        }
        if internal_reference:
            files["index.mjs"] = 'import { Fast } from "./facade.mjs";\nexport const Stable = Fast;\n'
        revision = commit(provider, files)
        git(provider, "tag", "v" + version, revision)
    member = "Stable" if internal_reference else "Fast"
    base = commit(app, {"package.json": manifest(package, "3.0.0"),
                        "run.ts": f'import {{ {member} }} from "{package}";\n'})
    affected = commit(app, {"package.json": manifest(package, "4.0.0")})
    fixed = commit(app, {"package.json": manifest(package, "5.0.0")})
    options = {"max_calls": 1, "dependency_sources": {package: provider}}
    model = Capture()
    result = review_git(app, base, affected, model, **options)
    candidate, = result["versioned_import_candidates"]
    assert candidate["member"] == member
    ambiguity = {"path": facade, "member": "Fast",
                 "bindings": [("origin.mjs", "Original"), ("right.mjs", "Fast")]}
    if internal_reference:
        ambiguity.update(reference_path="index.mjs", reference_line=1)
    assert candidate["ambiguous_export"] == ambiguity
    assert "distinct bindings" in model.requests[0]["related_source"]
    control = review_git(app, affected, fixed, Capture(), **options)
    assert control["cross_repository"]["status"] == "checked"
    assert control["cross_repository"]["candidate_count"] == 0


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


def test_nested_node_esm_conditions_select_runtime_and_preserve_blocked_targets(js_pair):
    app, provider, package, _, _, _ = js_pair
    releases = {
        "3.0.0": ({"import": {"types": "./index.d.ts", "default": "./runtime.mjs"}}, True),
        "4.0.0": ({"import": {"types": "./index.d.ts", "node": {"default": "./runtime.mjs"}},
                   "default": "./fallback.mjs"}, False),
        "5.0.0": ({"import": {"types": "./index.d.ts", "require": "./index.cjs"},
                   "node": {"default": "./fallback.mjs"}}, False),
        "6.0.0": ({"import": {"default": None}, "default": "./fallback.mjs"}, False),
        "7.0.0": ({"default": "./fallback.mjs", "import": {"node": "./runtime.mjs"},
                   "browser": "./unknown.mjs"}, False),
        "8.0.0": (None, False),
    }
    for version, (conditions, runtime_valid) in releases.items():
        revision = commit(provider, {
            "package.json": json.dumps({"name": package, "version": version, "main": "./fallback.mjs",
                                        "exports": {".": conditions} if conditions is not None else None}),
            "runtime.mjs": f"export const {'Fast' if runtime_valid else 'Replacement'} = 4;\n",
            "fallback.mjs": "export const Fast = 7;\n",
            "index.cjs": "exports.Fast = 9;\n",
            "index.d.ts": "export declare const Fast: number;\n",
        })
        git(provider, "tag", "v" + version, revision)
    base = commit(app, {"package.json": manifest(package, "3.0.0"),
                        "run.ts": f'import {{ Fast }} from "{package}";\n'})
    affected = commit(app, {"package.json": manifest(package, "4.0.0")})
    fixed = commit(app, {"package.json": manifest(package, "5.0.0")})
    blocked = commit(app, {"package.json": manifest(package, "6.0.0")})
    early_default = commit(app, {"package.json": manifest(package, "7.0.0")})
    legacy = commit(app, {"package.json": manifest(package, "8.0.0")})
    opts = {"max_calls": 1, "dependency_sources": {package: provider}}
    model = Capture()
    introducing = review_git(app, base, affected, model, **opts)
    candidate, = introducing["versioned_import_candidates"]
    assert candidate["member"] == "Fast" and candidate["compatible_version"] == "3.0.0"
    assert "runtime.mjs" in model.requests[0]["related_source"]
    assert introducing["cross_repository"]["status"] == "checked"
    for head in (fixed, early_default, legacy):
        report = review_git(app, affected, head, Capture(), **opts)
        assert report["cross_repository"]["status"] == "checked"
        assert report["cross_repository"]["candidate_count"] == 0
    blocked_model = Capture()
    blocked_report = review_git(app, base, blocked, blocked_model, **opts)
    coverage = blocked_report["cross_repository"]
    assert coverage["status"] == "checked" and coverage["candidate_count"] == 1
    blocked_candidate, = blocked_report["versioned_import_candidates"]
    assert blocked_candidate["blocked_package_export"] == {
        "path": "package.json", "line": 1, "subpath": ".", "conditions": ["import", "default"],
    }
    assert "selected null target blocks" in blocked_model.requests[0]["related_source"]
    repair = review_git(app, blocked, fixed, Capture(), **opts)
    assert repair["cross_repository"]["status"] == "checked"
    assert repair["cross_repository"]["candidate_count"] == 0


def test_known_blocked_subpath_is_separate_from_available_package_root(js_pair):
    app, provider, package, _, _, _ = js_pair
    manifests = {}
    for version, target in (("3.0.0", "./feature.mjs"), ("4.0.0", None)):
        metadata = json.dumps({
            "name": package, "version": version,
            "exports": {".": "./index.mjs", "./feature": target},
        }, indent=2) + "\n"
        manifests[version] = metadata
        revision = commit(provider, {
            "package.json": metadata,
            "index.mjs": "export const Stable = 1;\n",
            "feature.mjs": "export const Fast = 4;\n",
        })
        git(provider, "tag", "v" + version, revision)
    base = commit(app, {
        "package.json": manifest(package, "3.0.0"),
        "run.ts": f'import {{ Stable }} from "{package}";\nimport {{ Fast }} from "{package}/feature";\n',
    })
    head = commit(app, {"package.json": manifest(package, "4.0.0")})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    candidate, = report["versioned_import_candidates"]
    line = next(i for i, text in enumerate(manifests["4.0.0"].splitlines(), 1) if '"./feature": null' in text)
    assert candidate["module"] == f"{package}/feature" and candidate["member"] == "Fast"
    assert candidate["blocked_package_export"] == {
        "path": "package.json", "line": line, "subpath": "./feature", "conditions": [],
    }


def test_node_subpath_patterns_distinguish_absence_and_selected_targets(js_pair):
    app, provider, package, _, _, _ = js_pair
    subpath = "./features/format.js"
    pattern = "./features/*.js"
    releases = {
        "3.0.0": {subpath: "./feature.mjs"},
        "4.0.0": {},
        "5.0.0": {"./*": "./wrong.mjs", "./features/*": "./wrong.mjs",
                  pattern: {"import": {"default": "./runtime/*-*.mjs"}}},
        "6.0.0": {"./*": "./feature.mjs", pattern: None},
        "7.0.0": {pattern: None, subpath: "./feature.mjs"},
        "8.0.0": {"./*": "./feature.mjs", pattern: {"require": "./feature.mjs"}},
    }
    for version, mapping in releases.items():
        revision = commit(provider, {
            "package.json": json.dumps({
                "name": package, "version": version, "exports": {".": "./index.mjs", **mapping},
            }, indent=2) + "\n",
            "index.mjs": "export const Stable = 1;\n",
            "feature.mjs": "export const Fast = 4;\n",
            "runtime/format-format.mjs": "export const Fast = 7;\n",
            "wrong.mjs": "export const Wrong = 2;\n",
        })
        git(provider, "tag", "v" + version, revision)
    pins = {}
    for version in releases:
        files = {"package.json": manifest(package, version)}
        if not pins:
            files["run.ts"] = f'import {{ Fast }} from "{package}/features/format.js";\n'
        pins[version] = commit(app, files)
    opts = {"max_calls": 1, "dependency_sources": {package: provider}}
    for version, reason in (("4.0.0", "unexported_subpath"), ("6.0.0", "null_target"),
                            ("8.0.0", "unmatched_conditions")):
        report = review_git(app, pins["3.0.0"], pins[version], Capture(), **opts)
        candidate, = report["versioned_import_candidates"]
        failure = candidate["blocked_package_export"]
        assert failure["subpath"] == subpath and failure.get("reason", "null_target") == reason
        assert failure.get("pattern") == (None if version == "4.0.0" else pattern)
        assert report["cross_repository"]["status"] == "checked"
    for version in ("5.0.0", "7.0.0"):
        report = review_git(app, pins["4.0.0"], pins[version], Capture(), **opts)
        assert report["cross_repository"]["status"] == "checked"
        assert report["cross_repository"]["candidate_count"] == 0


def test_node_export_arrays_fall_back_only_during_target_selection(js_pair):
    app, provider, package, _, _, _ = js_pair
    releases = {
        "3.0.0": [None, "./good.mjs"],
        "4.0.0": {"import": ["./limited.mjs", "./good.mjs"]},
        "5.0.0": {"import": ["../invalid.mjs", False, "./nested/../limited.mjs",
                            {"require": "./limited.mjs"}, "./good.mjs"]},
        "6.0.0": ["./absent.mjs", "./good.mjs"],
        "7.0.0": {"import": [None, []], "default": "./good.mjs"},
        "8.0.0": {"import": [None, "../invalid.mjs"], "default": "./good.mjs"},
        "9.0.0": {"import": ["../invalid.mjs", None], "default": "./good.mjs"},
        "10.0.0": {"import": [{"require": "./limited.mjs"}], "default": "./good.mjs"},
        "11.0.0": ["./legacy.cjs", "./good.mjs"],
    }
    for version, exports in releases.items():
        revision = commit(provider, {
            "package.json": json.dumps({"name": package, "version": version, "exports": exports}, indent=2),
            "good.mjs": "export const Fast = 7;\n",
            "limited.mjs": "export const Slow = 2;\n",
            "legacy.cjs": "exports.Fast = 8;\n",
        })
        git(provider, "tag", "v" + version, revision)
    pins = {}
    for version in releases:
        files = {"package.json": manifest(package, version)}
        if not pins:
            files["run.ts"] = f'import {{ Fast }} from "{package}";\n'
        pins[version] = commit(app, files)
    opts = {"max_calls": 1, "dependency_sources": {package: provider}}
    model = Capture()
    report = review_git(app, pins["3.0.0"], pins["4.0.0"], model, **opts)
    candidate, = report["versioned_import_candidates"]
    assert candidate["member"] == "Fast" and "limited.mjs" in model.requests[0]["related_source"]
    for version in ("5.0.0", "10.0.0"):
        repaired = review_git(app, pins["4.0.0"], pins[version], Capture(), **opts)
        assert repaired["cross_repository"]["status"] == "checked"
        assert repaired["cross_repository"]["candidate_count"] == 0
    for version in ("6.0.0", "8.0.0", "11.0.0"):
        unresolved = review_git(app, pins["3.0.0"], pins[version], Capture(), **opts)
        assert unresolved["cross_repository"]["status"] == "partial"
        assert unresolved["cross_repository"]["candidate_count"] == 0
    for version, reason in (("7.0.0", "empty_target_array"), ("9.0.0", "null_target")):
        blocked = review_git(app, pins["3.0.0"], pins[version], Capture(), **opts)
        candidate, = blocked["versioned_import_candidates"]
        failure = candidate["blocked_package_export"]
        assert failure.get("reason", "null_target") == reason
        assert failure["conditions"] == ["import"] and failure["target_indices"] == [1]


def write_npm_archive(path, contents):
    with tarfile.open(path, "w:gz") as archive:
        for name, text in contents.items():
            body = text.encode()
            entry = tarfile.TarInfo("package/" + name)
            entry.size = len(body)
            archive.addfile(entry, BytesIO(body))


def test_local_npm_archive_distinguishes_missing_git_entry_and_packaged_entry(js_pair, tmp_path, capsys):
    app, provider, package, _, _, _ = js_pair
    metadata = {"name": package, "version": "3.0.0", "exports": ["./absent.mjs", "./fallback.mjs"]}
    revision = commit(provider, {
        "package.json": json.dumps(metadata),
        "fallback.mjs": "export const Fast = 7;\n",
    })
    git(provider, "tag", "v3.0.0", revision)
    base = commit(app, {"package.json": manifest(package, "2.0.0"),
                        "run.ts": f'import {{ Fast }} from "{package}";\n'})
    head = commit(app, {"package.json": manifest(package, "3.0.0")})
    report = review_git(app, base, head, Capture(), max_calls=1, dependency_sources={package: provider})
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report))
    checked, = report["cross_repository"]["checks"]
    assert checked["missing_entry"] == {"module": package, "path": "absent.mjs", "members": ["Fast"]}
    assert report["cross_repository"]["status"] == "partial"

    for label, exports, files, path, status, export_status in (
        ("source_only", metadata["exports"], {}, "absent.mjs", "missing", None),
        ("packaged", metadata["exports"], {"absent.mjs": "export const Fast = 9;"},
         "absent.mjs", "present", "present"),
        ("missing_member", metadata["exports"], {"absent.mjs": "export const Slow = 9;"},
         "absent.mjs", "present", "missing"),
        ("broken_link", metadata["exports"], {"absent.mjs": 'export { Fast } from "./missing.mjs";'},
         "absent.mjs", "present", "link_failed"),
        ("different_entry", "./dist/generated.mjs", {"dist/generated.mjs": "export const Fast = 9;"},
         "dist/generated.mjs", "present", "present"),
    ):
        archive_path = tmp_path / f"{label}.tgz"
        contents = {
            "package.json": json.dumps({**metadata, "exports": exports}) + "\n",
            "fallback.mjs": "export const Fast = 7;\n",
            **files,
        }
        write_npm_archive(archive_path, contents)
        assert cli.main(["review-package-entry", str(report_path), str(archive_path)]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["archive_sha256"] == sha256(archive_path.read_bytes()).hexdigest()
        checked_artifact, = result["checks"]
        assert checked_artifact == {
            "module": package, "consumer_path": "run.ts", "git_revision": revision,
            "git_entry": "absent.mjs", "archive_entry": path, "status": status,
            **({"export_checks": [{"member": "Fast", "status": export_status}]} if export_status else {}),
            **({"link_failure": {"path": "absent.mjs", "line": 1, "target_path": "missing.mjs"}}
               if export_status == "link_failed" else {}),
        }
    assert json.loads(report_path.read_text()) == report
    legacy_report = tmp_path / "legacy-report.json"
    del checked["missing_entry"]["members"]
    legacy_report.write_text(json.dumps(report))
    assert cli.main(["review-package-entry", str(legacy_report), str(archive_path)]) == 0
    assert "export_checks" not in json.loads(capsys.readouterr().out)["checks"][0]
    truncated = tmp_path / "truncated.tgz"
    truncated.write_bytes(archive_path.read_bytes()[:-8])
    assert cli.main(["review-package-entry", str(report_path), str(truncated)]) != 0


def test_npm_archive_matches_the_nearest_lock_integrity_before_checking_exports(js_pair, tmp_path, capsys):
    app, provider, package, _, _, _ = js_pair
    metadata = json.dumps({"name": package, "version": "3.0.0", "exports": "./dist.mjs"})
    release = commit(provider, {"package.json": metadata})
    git(provider, "tag", "v3.0.0", release)
    archives = {tag: tmp_path / f"{tag}.tgz" for tag in ("wanted", "other")}
    for tag, member in (("wanted", "Fast"), ("other", "Slow")):
        write_npm_archive(archives[tag], {"package.json": metadata, "dist.mjs": f"export const {member} = 1;\n"})

    def sri(tag, algorithm):
        digest = algorithm(archives[tag].read_bytes())
        return digest.name + "-" + b64encode(digest.digest()).decode()

    wrong_strong = sri("other", sha512)
    correct_strong = sri("wanted", sha512)
    expected = sri("other", sha256) + " " + correct_strong
    workspace = "packages/web"

    def lock(integrity):
        return json.dumps({"lockfileVersion": 3, "packages": {
            workspace: {"dependencies": {package: "3.0.0"}},
            f"node_modules/{package}": {"version": "3.0.0", "integrity": wrong_strong},
            f"{workspace}/node_modules/{package}": {"version": "3.0.0", "integrity": integrity},
        }}, indent=2) + "\n"

    before = commit(app, {
        f"{workspace}/package.json": manifest(package, "3.0.0"),
        f"{workspace}/run.ts": f'import {{ Fast }} from "{package}";\n',
        "package-lock.json": lock(wrong_strong),
    })
    after = commit(app, {"package-lock.json": lock(expected)})
    report = review_git(app, before, after, Capture(), max_calls=1, dependency_sources={package: provider})
    check, = report["cross_repository"]["checks"]
    assert check["version"] == "3.0.0" and check["lock_integrity"] == expected
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report))
    for tag in archives:
        assert cli.main(["review-package-entry", str(report_path), str(archives[tag])]) == 0
        output, = json.loads(capsys.readouterr().out)["checks"]
        assert output["lock_integrity"]["algorithm"] == "sha512"
        if tag == "wanted":
            assert output["lock_integrity"]["status"] == "matched"
            assert output["export_checks"] == [{"member": "Fast", "status": "present"}]
        else:
            assert output["lock_integrity"]["status"] == "mismatch"
            assert output["status"] == "unavailable" and output["archive_entry"] is None
            assert "export_checks" not in output

    source_with_entry = commit(provider, {"dist.mjs": "export const Fast = 1;\n"})
    git(provider, "tag", "-f", "v3.0.0", source_with_entry)
    report = review_git(app, after, before, Capture(), max_calls=1, dependency_sources={package: provider})
    check, = report["cross_repository"]["checks"]
    assert check["status"] == "checked" and "missing_entry" not in check
    assert check["archive_imports"] == {package: ["Fast"]}
    report_path.write_text(json.dumps(report))
    assert cli.main(["review-package-entry", str(report_path), str(archives["other"])]) == 0
    output, = json.loads(capsys.readouterr().out)["checks"]
    assert output["lock_integrity"]["status"] == "matched"
    assert output["export_checks"] == [{"member": "Fast", "status": "missing"}]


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
