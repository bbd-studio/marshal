import subprocess

from marshal_core.review_php_traits import php_trait_observations


def test_php_trait_evidence_links_concrete_declarations_and_simple_nested_uses(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    packages = {
        "Leaf.php": "trait Leaf {\n    public function label() {}\n}\n",
        "Wrapper.php": "trait Wrapper {\n    use Leaf;\n}\n",
        "Overrides.php": "trait Overrides {\n    use Leaf;\n    public function label() {}\n}\n",
        "Requirement.php": "trait Requirement {\n    abstract public function label();\n}\n",
    }
    for file, code in packages.items():
        (tmp_path / file).write_text("<?php\nnamespace Dependency;\n" + code)
    git("add", ".")
    git("commit", "-qm", "dependency")
    git("tag", "v1.0.0")

    project = "<?php\nnamespace Package;\ntrait Main {\n    public function label() {}\n}\n"
    locations = {"Main.php": {4: "changed_line"}}

    def read(side, _):
        source = project if side == "head" else project.replace("    public function label() {}\n", "")
        return source.splitlines(keepends=True)

    rows = php_trait_observations(locations, read, {"dependency": tmp_path})
    assert {row["declaration"]["trait"] for row in rows} == {"Dependency\\Leaf", "Dependency\\Overrides"}
    leaf = next(row for row in rows if row["declaration"]["trait"] == "Dependency\\Leaf")
    assert leaf["tag"] == "v1.0.0" and leaf["method"] == "label"
    assert leaf["importing_traits"] == [{"file": "Wrapper.php", "line": 4, "trait": "Dependency\\Wrapper"}]
    assert php_trait_observations(
        locations, lambda *_: project.splitlines(keepends=True), {"dependency": tmp_path},
    ) == []
