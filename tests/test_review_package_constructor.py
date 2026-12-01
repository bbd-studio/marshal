from base64 import b64encode
from hashlib import sha512
from io import BytesIO
import json
import tarfile

import pytest

from marshal_core import cli
from marshal_core.review_package_constructor import check_package_constructor


SOURCE = """\
if (useCustomLoader) {
    const Loader = require("example-loader").default ?? require("example-loader");
    output.loader = new Loader();
}
"""


def archive(tmp_path, entry):
    target = tmp_path / "example-loader.tgz"
    metadata = {
        "name": "example-loader",
        "version": "2.0.0",
        "type": "module",
        "exports": {"import": "./import.js", "require": "./require.js"},
    }
    with tarfile.open(target, "w:gz") as output:
        for path, content in {
            "package.json": json.dumps(metadata),
            "import.js": "export default class Loader {}",
            "require.js": entry,
        }.items():
            data = content.encode()
            member = tarfile.TarInfo("package/" + path)
            member.size = len(data)
            output.addfile(member, BytesIO(data))
    return target, "sha512-" + b64encode(sha512(target.read_bytes()).digest()).decode()


def test_cli_checks_constructor_against_the_require_entry(tmp_path, capsys):
    source = tmp_path / "startup.ts"
    source.write_text(SOURCE)
    target, integrity = archive(tmp_path, "export class Loader {}")
    assert cli.main(["review-package-constructor", str(source), str(target),
                     "--integrity", integrity]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "nonconstructible_namespace"
    assert report["entry"] == "require.js"
    assert report["exports"] == ["Loader"]
    assert report["uses"] == [{"binding": "Loader", "require_line": 2, "constructor_line": 3}]
    assert report["lock_integrity"]["status"] == "matched"


@pytest.mark.parametrize("entry", [
    "export default class Loader {}",
    "class Loader {}; export { Loader as 'module.exports' };",
])
def test_constructor_check_does_not_assert_namespace_when_interop_export_exists(tmp_path, entry):
    source = tmp_path / "startup.ts"
    source.write_text(SOURCE)
    target, integrity = archive(tmp_path, entry)
    assert check_package_constructor(source, target, integrity)["status"] == "undetermined"


def test_constructor_check_requires_archive_provenance_and_unshadowed_require(tmp_path):
    source = tmp_path / "startup.ts"
    source.write_text("function create(require) {\n" + SOURCE + "}")
    target, integrity = archive(tmp_path, "export class Loader {}")
    assert check_package_constructor(source, target, "sha512-invalid")["status"] == "unavailable"
    assert check_package_constructor(source, target, integrity)["status"] == "no_matching_use"


@pytest.mark.parametrize("grouped", [False, True])
def test_git_review_derives_archive_integrity_from_the_classic_lock(tmp_path, grouped):
    import subprocess

    from marshal_core.review_git import review_git

    def git(*args):
        subprocess.run(["git", "-C", checkout, *args], check=True, stdout=subprocess.DEVNULL)

    checkout = tmp_path / "app"
    checkout.mkdir()
    target, integrity = archive(tmp_path, "export class Loader {}")
    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (checkout / "package.json").write_text(json.dumps({"dependencies": {"example-loader": "^2.0.0"}}))
    (checkout / "yarn.lock").write_text(
        '# yarn lockfile v1\n\n"example-loader@^2.0.0":\n'
        '  version "2.0.0"\n'
        '  resolved "https://registry.yarnpkg.com/example-loader/-/example-loader-2.0.0.tgz"\n'
        f"  integrity {integrity}\n"
    )
    source = checkout / "startup.cjs"
    source.write_text(SOURCE.replace(
        'const Loader = require("example-loader").default ?? require("example-loader");',
        'const {Loader} = require("example-loader");',
    ))
    examples = [checkout / f"example-{n}.txt" for n in range(2)] if grouped else []
    for example in examples:
        example.write_text("".join(f"example {n}: red\n" for n in range(42)))
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text(SOURCE)
    for example in examples:
        example.write_text(example.read_text().replace("red", "blue"))
    git("commit", "-qam", "head")

    class Capture:
        name = "capture"

        def complete(self, system, user, max_tokens):
            data = json.loads(user)
            assert ("Integrity-verified npm archive facts" in data["related_source"]) == (
                "startup.cjs" in data["patch"])
            return '{"findings":[]}', {}

    result = review_git(checkout, "HEAD^", "HEAD", Capture(), max_calls=4 if grouped else 1,
                        max_input_chars=1950 if grouped else 95_000, split_large_patch=grouped,
                        npm_constructor_archives=(target,))
    assert result["status"] == "complete"
    if grouped:
        assert result["investigation"]["mode"] == "full_patch_hunk_groups"
        [unit] = result["package_constructor_units"]
        [fact] = unit["observations"]
    else:
        [fact] = result["investigation"]["package_constructor_observations"]
    assert fact["lock_path"] == "yarn.lock" and fact["lock_line"] == 4
    assert fact["lock_integrity"]["status"] == "matched"
    assert fact["entry"] == "require.js"
    assert fact["uses"][0]["require_line"] == 2
