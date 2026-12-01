"""Exercise state source retrieval across a real Git revision pair."""

import subprocess

from marshal_core.review_async_state import git_async_state_evidence
from marshal_core.review_git import _git
from marshal_core.review_patch_locations import patch_locations


def test_timeout_evidence_follows_pinned_background_write(tmp_path):
    def git(*args, **kwargs):
        return _git(tmp_path, *args, **kwargs)

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "library").mkdir()
    (tmp_path / "library" / "state.ts").write_text(
        "export async function saveState(record, value) {\n"
        "  await database.update({ id: record.id }, { value });\n"
        "}\n"
    )
    (tmp_path / "library" / "timeout.ts").write_text(
        "export function withDeadline(work, delay) {\n"
        "  return Promise.race([work, timer(delay)]);\n"
        "}\n"
    )
    job = tmp_path / "job.ts"
    job.write_text(
        "async function finish(record) {\n"
        "  await waitForClose();\n"
        "  await saveState(record, record.value);\n"
        "}\n"
        "async function release(record) {\n"
        "  await finish(record);\n"
        "}\n"
    )

    def commit():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "fixture")
        return git("rev-parse", "HEAD").strip()

    base = commit()
    job.write_text(job.read_text().replace(
        "  await finish(record);", "  const work = finish(record);\n  await withDeadline(work, 5);",
    ))
    head = commit()
    job.write_text("not the committed source")

    revisions = {"base": base, "head": head}

    def read(side, path):
        return git("show", f"{revisions[side]}:{path}").splitlines(keepends=True)

    rows = git_async_state_evidence(patch_locations(git("diff", base, head)), read, head, git)

    assert any(row["role"] == "work started before timeout" and row["symbol"] == "finish" for row in rows)
    assert any(row["path"] == "library/state.ts" and "database.update" in row["source"] for row in rows)
    assert any(row["path"] == "library/timeout.ts" and "Promise.race" in row["source"] for row in rows)
    assert all("not the committed source" not in row["source"] for row in rows)


def test_queue_payload_key_bridges_unchanged_worker_source():
    from marshal_core.review_async_state import async_state_evidence

    sources = {
        "producer.ts": (
            "async function start(documentId) {\n"
            "  await enqueueDocument(documentId);\n"
            "}\n"
            "async function enqueueDocument(documentId) {\n"
            "  const envelope = { documentId };\n"
            "  await queue.addJob(envelope);\n"
            "}\n"
        ),
        "worker.ts": (
            "async function process(job) {\n"
            "  const { documentId } = job.payload;\n"
            "  return await storage.loadDocument(documentId);\n"
            "}\n"
        ),
    }

    def read(side, path):
        return sources.get(path, "").splitlines(keepends=True) if side == "head" else []

    rows = async_state_evidence(
        {"producer.ts": {2: "changed_line"}}, read, lambda _: [],
        payload_consumers=lambda key: ["worker.ts"] if key == "documentId" else [],
    )

    reads = [row for row in rows if row["role"] == "possible durable read in queue consumer"]
    assert [(row["path"], row["line"], row["symbol"]) for row in reads] == [("worker.ts", 3, "documentId")]


def test_queue_trace_resolves_typed_writer_and_transform_in_source_order():
    from marshal_core.review_async_state import async_state_evidence

    sources = {
        "producer.ts": (
            "export class Producer {\n"
            "  constructor(private records: Records, private hooks: Hooks) {}\n"
            "  async submit(document) {\n"
            "    const documentId = await this.records.add(document);\n"
            "    return this.finish(document, documentId);\n"
            "  }\n"
            "  async finish(document, documentId) {\n"
            "    await this.prepareDocument(document);\n"
            "    await this.enqueueDocument({ documentId });\n"
            "  }\n"
            "  async prepareDocument(document) { await this.hooks.run(document); }\n"
            "}\n"
        ),
        "records.ts": (
            "export class Records {\n"
            "  async add(document) {\n"
            "    const payload = { content: document.content };\n"
            "    return db.create(payload);\n"
            "  }\n"
            "}\n"
        ),
        "hooks.ts": (
            "export class Hooks {\n"
            "  run(document) { this.writeMutations(document); }\n"
            "  writeMutations(document) { document.content = 'updated'; }\n"
            "}\n"
        ),
        "worker.ts": (
            "async function process(job) {\n"
            "  const { documentId } = job.payload;\n"
            "  return db.loadDocument(documentId);\n"
            "}\n"
        ),
    }

    def read(side, path):
        return sources.get(path, "").splitlines(keepends=True) if side == "head" else []

    bindings = {"Records": ["records.ts"], "Hooks": ["hooks.ts"]}
    rows = async_state_evidence(
        {"producer.ts": {9: "changed_line"}}, read, lambda symbol: bindings.get(symbol, []),
        payload_consumers=lambda key: ["worker.ts"] if key == "documentId" else [],
    )
    observed = {(row["role"], row["path"], row["line"]) for row in rows}
    assert ("ordered call before queue handoff", "producer.ts", 4) in observed
    assert ("payload passed to possible persistence call", "records.ts", 3) in observed
    assert ("possible persistence call", "records.ts", 4) in observed
    assert ("possible mutation before queue handoff", "hooks.ts", 3) in observed
    assert ("possible durable read in queue consumer", "worker.ts", 3) in observed


def test_queue_handoff_request_keeps_producer_patch_and_pinned_consumer_only():
    import json
    from marshal_core.review_async_state import queue_handoff_input

    def change(path, replacement):
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+{replacement}\n"

    producer = change("producer.ts", "enqueue(orderId)")
    test = change("producer.test.ts", "test()")
    rows = [
        {"path": "producer.ts", "role": "queue path call", "source": "enqueue(orderId)"},
        {"path": "worker.ts", "role": "possible durable read in queue consumer", "source": "load(orderId)"},
        {"path": "close.ts", "role": "changed timeout boundary", "source": "timedOut()"},
    ]
    payload = json.loads(queue_handoff_input(producer + test, rows, 5_000))
    assert payload["patch"] == producer
    assert "load(orderId)" in payload["related_source"]
    assert "timedOut()" not in payload["related_source"]
    assert queue_handoff_input(producer, rows, 10) is None


def test_named_queue_envelope_resolves_a_destructured_handler_and_its_state_read():
    from marshal_core.review_async_state import async_state_evidence

    sources = {
        "producer.ts": "async function start(entryId) { await queue.add(ImportJob.name, { entryId }); }\n",
        "handlers.ts": (
            "export class ImportJob {\n"
            "  async perform({ entryId }) { await this.processEntry({ entryId }); }\n"
            "  async processEntry({ entryId }) { return await db.loadEntry({ entryId }); }\n"
            "}\n"
        ),
    }

    def read(side, path):
        return sources.get(path, "").splitlines(keepends=True) if side == "head" else []

    rows = async_state_evidence(
        {"producer.ts": {1: "changed_line"}}, read,
        lambda name: ["handlers.ts"] if name == "ImportJob" else [],
        payload_consumers=lambda _: [],
    )
    assert any(row["path"] == "handlers.ts" and row["line"] == 3
               and row["role"] == "possible durable read in queue consumer" for row in rows)


def test_git_review_uses_shared_call_budget_for_queue_followup(tmp_path, monkeypatch):
    import json
    from marshal_core import review_async_state
    from marshal_core.review_git import review_git

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    producer = tmp_path / "producer.ts"
    worker = tmp_path / "worker.ts"
    producer.write_text("export function queue(recordId) { return send({ recordId }); }\n")
    worker.write_text("export function load(id) { return records.find(id); }\n")

    def commit():
        _git(tmp_path, "add", ".")
        _git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "fixture")
        return _git(tmp_path, "rev-parse", "HEAD").strip()

    base = commit()
    producer.write_text("export function queue(recordId) { return enqueue({ recordId }); }\n")
    worker.write_text("export function load(id) { return records.findLatest(id); }\n")
    head = commit()
    rows = [
        {"path": "producer.ts", "role": "queue path call", "source": "enqueue({ recordId })"},
        {"path": "worker.ts", "role": "possible durable read in queue consumer", "source": "records.findLatest(id)"},
    ]
    monkeypatch.setattr(review_async_state, "git_async_state_evidence", lambda *args, **kwargs: rows)

    class Model:
        name = "test"

        def __init__(self):
            self.requests = []

        def complete(self, system, user, max_tokens):
            self.requests.append(json.loads(user))
            return '{"findings":[]}', {}

    model = Model()
    report = review_git(tmp_path, base, head, model, max_calls=2, check_async_state=True)
    assert len(model.requests) == 2
    assert "worker.ts" in model.requests[0]["patch"]
    assert "worker.ts" not in model.requests[1]["patch"]
    assert "records.findLatest(id)" in model.requests[1]["related_source"]
    assert report["calls"][-1]["stage"] == "queue_handoff"


def test_child_environment_evidence_requires_closed_native_launch_options():
    from marshal_core.review_async_state import async_state_evidence, render_async_state_evidence

    native_import = "import { spawn } from 'node:child_process';\n"
    closed = "const task = spawn(file, [], { env: Object.assign(Object.create(null), { CONFIG_NAMES: process.env.CONFIG_NAMES }) });\n"
    spread = "const task = spawn(file, [], { env: { ...process.env, CONFIG_NAMES: process.env.CONFIG_NAMES } });\n"

    def observe(source):
        return async_state_evidence(
            {"launcher.ts": {2: "changed_line"}}, lambda *_: source.splitlines(keepends=True), lambda _: [],
        )

    rows = observe(native_import + closed)
    assert len(rows) == 1 and rows[0]["role"] == "closed child environment"
    assert "distinguish the list from the values" in render_async_state_evidence(rows)
    assert not any(row["role"] == "closed child environment" for row in observe(native_import + spread))
    assert not any(row["role"] == "closed child environment" for row in observe(closed))
