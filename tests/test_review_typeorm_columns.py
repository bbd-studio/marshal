from base64 import b64encode
from hashlib import sha512
from io import BytesIO
import json
import subprocess
import tarfile

import pytest

from marshal_core.review_git import review_git
from marshal_core.review_pnpm_lock import pnpm_registry_pin


def registry_archive(path):
    members = {
        "package.json": '{"name":"typeorm","version":"0.3.20"}',
        "driver/postgres/PostgresDriver.js": """
class PostgresDriver {
  constructor() { this.supportedDataTypes = ["text", "timestamp without time zone"]; }
  normalizeType(column) {
    if (column.type === Date || column.type === "timestamp") {
      return "timestamp without time zone";
    } else if (column.type === "simple-json") {
      return "text";
    } else {
      return column.type || "";
    }
  }
}
""",
        "metadata-builder/EntityMetadataValidator.js": """
if (driver.supportedDataTypes.indexOf(normalizedColumn) === -1)
  throw new DataTypeNotSupportedError(column, normalizedColumn, driver.options.type);
""",
    }
    with tarfile.open(path, "w:gz") as archive:
        for name, text in members.items():
            data = text.encode()
            info = tarfile.TarInfo("package/" + name)
            info.size = len(data)
            archive.addfile(info, BytesIO(data))
    return "sha512-" + b64encode(sha512(path.read_bytes()).digest()).decode()


def lock(integrity):
    return f"""lockfileVersion: '9.0'
catalogs:
  default:
    typeorm:
      specifier: 0.3.20
      version: 0.3.20
importers:
  packages/inventory:
    dependencies:
      typeorm:
        specifier: 'catalog:'
        version: 0.3.20(pg@8.0.0)
packages:
  typeorm@0.3.20:
    resolution: {{integrity: {integrity}}}
"""


def test_pnpm_registry_pin_rejects_drift_in_workspace_catalog():
    content = lock("sha512-test")
    kwargs = {"owner": "packages/inventory", "package": "typeorm", "declaration": "catalog:",
              "sections": ("dependencies",)}
    assert pnpm_registry_pin(content, **kwargs)[:1] == ("0.3.20",)
    assert pnpm_registry_pin(content.replace("(pg@8.0.0)", "(pg@8.0.0(adapter@1.0.0))"), **kwargs)[:1] == ("0.3.20",)
    with pytest.raises(ValueError, match="catalog does not match"):
        pnpm_registry_pin(content.replace("version: 0.3.20\n", "version: 0.3.21\n"), **kwargs)
    with pytest.raises(ValueError, match="unpatched registry release"):
        pnpm_registry_pin(content.replace("(pg@8.0.0)", "(patch_hash=abc)(pg@8.0.0)"), **kwargs)


def test_integrity_pinned_postgres_contract_reaches_the_changed_review_unit(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    package = tmp_path / "packages/inventory"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"dependencies":{"typeorm":"catalog:"}}')
    archive = tmp_path / "typeorm.tgz"
    (tmp_path / "pnpm-lock.yaml").write_text(lock(registry_archive(archive)))
    entity = package / "Inventory.ts"
    entity.write_text(
        "import { Column as DatabaseColumn } from 'typeorm';\n"
        "export class Inventory {\n"
        "  @DatabaseColumn('datetime') existing!: Date;\n"
        "  @DatabaseColumn('timestamp') reported!: Date;\n"
        "}\n"
    )
    git("add", "packages", "pnpm-lock.yaml")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    entity.write_text(
        "import { Column as DatabaseColumn } from 'typeorm';\n"
        "export class Inventory {\n"
        "  @DatabaseColumn({type:'datetime', nullable:true}) existing!: Date;\n"
        "  @DatabaseColumn('simple-json') reported!: object;\n"
        "  @DatabaseColumn({type:'blob'}) invalid!: unknown;\n"
        "}\n"
    )
    for index in range(10):
        (package / f"other{index}.ts").write_text(
            f"export const value{index} = [" + ", ".join(repr("entry_" + str(n)) for n in range(80)) + "];\n")
    git("add", "packages")
    git("commit", "-qm", "head")

    class Model:
        name = "test"

        def complete(self, system, user, max_tokens):
            content = json.loads(user)
            if "Integrity-pinned TypeORM" in content["related_source"]:
                assert "Inventory.ts" in content["patch"]
            return '{"findings":[]}', {}

    result = review_git(tmp_path, base, "HEAD", Model(), split_large_patch=True,
                        max_input_chars=6500, typeorm_archives=(archive,))
    unit, = result["typeorm_column_units"]
    observation, = unit["observations"]
    assert observation["field"] == "invalid"
    assert observation["type"] == "blob"
    assert observation["lock_path"] == "pnpm-lock.yaml"
