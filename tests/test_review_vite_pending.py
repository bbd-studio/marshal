from marshal_core.review_vite_pending import vite_pending_observations


def test_vite_pending_evidence_requires_changed_fetch_and_matching_runtime():
    path = "packages/demo/src/modules.ts"
    manifest = "packages/demo/package.json"
    source = """import type { DevEnvironment as Runner } from 'vite';
async function walk(env: Runner, node: Module): Promise<void> {
  for (const child of node.importedModules) {
    await env.fetchModule(child.id);
    await walk(env, child);
  }
}
"""

    def observe(text=source, version="^7.3.1", line=4):
        def read(side, filename):
            return {
                path: text.splitlines(keepends=True),
                manifest: ['{"dependencies":{"vite":"' + version + '"}}'],
            }.get(filename, [])

        return vite_pending_observations({path: {line: "changed_line"}}, read)

    assert observe() == [{
        "path": path, "function": "walk", "fetch_line": 4, "recursive_line": 5,
        "manifest": manifest, "declared_vite": "^7.3.1",
    }]
    assert observe(line=3) == []
    assert observe(version="^8.0.0") == []
    assert observe(source.replace("from 'vite'", "from 'another-runner'")) == []
    assert observe(source.replace("walk(env, child)", "visit(env, child)")) == []
    assert observe(source.replace("    await env", "    const env = child.loader;\n    await env"), line=5) == []
