import json

from marshal_core.review_state_reconciliation import reconciliation_input, reconciliation_observations


def _git_for(symbols):
    def git(*args, **kwargs):
        key = args[args.index("-e") + 1]
        return "".join(f"pinned:{path}\0" for path in symbols.get(key, ()))
    return git


def test_locked_deletion_traces_caller_initialization_and_the_followup_sync():
    files = {
        "reconciler.ts": (
            "export class Reconciler {\n"
            "  async start(desired) {\n"
            "    const deleted = await db.withLock(async () => { await store.deleteOld(); return ['key']; });\n"
            "    await local.refreshKeys([...desired, ...deleted]);\n"
            "  }\n"
            "}\n"
        ),
        "boot.ts": (
            "async function init() { await local.load(); return container.get(Reconciler).start(desired); }\n"
        ),
        "local.ts": "export class Local { async refreshKeys(keys) { return store.find(keys); } }\n",
    }
    rows = reconciliation_observations({"reconciler.ts": {3: "changed_line"}},
        lambda _, path: files.get(path, "").splitlines(keepends=True),
        "pinned", _git_for({"Reconciler": ["reconciler.ts", "boot.ts"], "refreshKeys": ["local.ts"]}))
    assert len(rows) == 1
    assert {item["role"] for item in rows[0]["evidence"]} == {
        "locked persistent mutation", "refresh after lock", "callee source", "caller source",
    }
    patch = (
        "diff --git a/reconciler.ts b/reconciler.ts\n--- a/reconciler.ts\n+++ b/reconciler.ts\n"
        "@@ -3 +3 @@\n-old\n+new\n"
    )
    payload = json.loads(reconciliation_input(patch, rows, 10_000))
    assert payload["patch"] == patch
    assert "await local.load()" in payload["related_source"]
    assert reconciliation_input(patch, rows, 10) is None


def test_ignore_conflict_traces_creation_and_related_deletion_sources():
    files = {
        "db.ts": "export class Store { async insertRow(row) { return query.insert().values(row).orIgnore(); } }\n",
        "provision.ts": "export function seedEntry(key, shape) { return store.insertRow({ id: key, shape }); }\n",
        "service.ts": (
            "export class Service {\n"
            "  async create(id, shape) { return seedEntry(id, shape); }\n"
            "  async delete(id) { return index.deleteEntry(id); }\n"
            "}\n"
        ),
    }
    rows = reconciliation_observations({"db.ts": {1: "changed_line"}, "service.ts": {3: "changed_line"}},
        lambda _, path: files.get(path, "").splitlines(keepends=True),
        "pinned", _git_for({"insertRow": ["provision.ts"], "seedEntry": ["service.ts"]}))
    assert len(rows) == 1
    assert rows[0]["kind"] == "insert that retains conflicting records"
    assert any("index.deleteEntry" in item["source"] for item in rows[0]["evidence"])
