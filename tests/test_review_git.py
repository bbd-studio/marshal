import json
import subprocess
from hashlib import sha256

import httpx
import pytest

import marshal_core.review_git as git_review
from marshal_core import cli, review_api
from marshal_core.review_git import review_git
from marshal_core.review_patch_units import review_input


def test_repository_search_prefers_exact_definitions_over_earlier_references():
    references = [(f"imports/{i}.ts", 1, "import { Item } from './other';") for i in range(15)]
    prefixed = ("source/nearby.ts", 3, "export class ItemDetail {")
    file_match = ("source/Item.java", 4, "* Item is declared below")
    definition = ("source/complete-item.ts", 12, "export abstract class Item<T> {")
    matches = [*references, prefixed, file_match, definition]
    assert git_review._search_matches(iter(matches), "Item", scoped=False) == [
        definition, file_match, *references[:10],
    ]
    assert git_review._search_matches(iter(matches), "Item", scoped=True) == references[:12]
    assert git_review._search_matches(iter(matches), "Item extends", scoped=False) == references[:12]


def test_repository_search_finds_declaration_after_earlier_reference(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (tmp_path / "service.py").write_text("callback = lambda: prepare()\n\ndef prepare():\n    return 1\n")
    (tmp_path / "notes.py").write_text("# prepare is called by service.py\n")
    git("add", ".")
    git("commit", "-qm", "base")
    revision = git("rev-parse", "HEAD")
    assert git_review._search_revision(tmp_path, revision, "prepare", ()) == [
        ("service.py", 3, "def prepare():"),
        ("notes.py", 1, "# prepare is called by service.py"),
    ]
    assert git_review._search_revision(tmp_path, revision, "prepare", (":(literal)service.py",)) == [
        ("service.py", 1, "callback = lambda: prepare()"), ("service.py", 3, "def prepare():"),
    ]
    for index in range(257):
        (tmp_path / f"ref-{index:03}.py").write_text("prepare()\n")
    git("add", ".")
    git("commit", "-qm", "many references")
    assert git_review._search_revision(tmp_path, git("rev-parse", "HEAD"), "prepare", ())[0] == (
        "service.py", 3, "def prepare():",
    )


def test_receiver_search_finds_only_methods_of_the_named_go_type(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (tmp_path / "worker.go").write_text(
        "package sample\n"
        "func (w *Worker) Close() {}\n"
        "func (w Worker) Do() {}\n"
        "func (w Worker[T]) Reset() {}\n"
        "func (w *OtherWorker) Close() {}\n"
        "func (*Worker) CloseLater() {}\n"
    )
    (tmp_path / "example.md").write_text("func (w *Worker) Close() {}\n")
    git("add", ".")
    git("commit", "-qm", "baseline")
    revision = git("rev-parse", "HEAD")
    assert git_review._search_revision(tmp_path, revision, "Close", (), receiver="Worker") == [
        ("worker.go", 2, "func (w *Worker) Close() {}"),
    ]
    assert git_review._search_revision(
        tmp_path, revision, "Reset", (":(literal)worker.go",), receiver="Worker",
    ) == [("worker.go", 4, "func (w Worker[T]) Reset() {}")]
    accepted, rejected, _ = git_review._requests(
        '{"requests":[{"kind":"search","term":"Do","receiver":"Worker"},'
        '{"kind":"search","term":"Do"},{"kind":"search","term":"Worker.Do","receiver":"Worker"}]}'
    )
    assert [item.term for item in accepted] == ["Do"] and rejected == 2


def test_git_cli_uses_paired_fixtures_in_investigation_and_final_review(tmp_path, monkeypatch, capsys):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = tmp_path / "example.py"
    source.write_text("value = '0'\n")
    git("add", "example.py")
    git("commit", "-qm", "base")
    source.write_text("value = 0\n")
    git("commit", "-qam", "head")
    fixtures = tmp_path / "fixtures.json"
    payload = {
        "patch_sha256": sha256(git("diff", "--no-color", "HEAD^", "HEAD", "--").encode()).hexdigest(),
        "base_revision": git("rev-parse", "HEAD^").strip(),
        "head_revision": git("rev-parse", "HEAD").strip(),
        "definition_sha256": "a" * 64,
        "fixtures": [{"input": {"value": "0"}, "paths": ["example.py"], "impact": "wrong_result",
                      "base_details": {"serialized": "0"}, "head_details": {"serialized": 0}, "check": {
            "id": "typed-value", "title": "Zero remains a string", "expected": "0",
            "base": {"status": "observed", "value": "0"}, "head": {"status": "observed", "value": 0},
        }}],
    }
    fixtures.write_text(json.dumps(payload))
    prompts = []

    def post(url, **request):
        data = json.loads(request["json"]["messages"][1]["content"])
        prompts.append(data["related_source"])
        text = ('{"requests":[{"kind":"read","path":"example.py","line":1}]}' if len(prompts) == 1
                else '{"findings":[]}')
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": text}}],
        })

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setenv("MARSHAL_API_KEY", "test-token")
    args = ["review-git", str(tmp_path), "HEAD^", "HEAD", "--model", "test",
            "--base-url", "https://review.example/v1", "--max-calls", "2", "--value-fixtures", str(fixtures)]
    assert cli.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    check, = result["verified_regressions"]
    assert check["check_id"] == "typed-value" and check["impact"] == "wrong_result"
    assert len(prompts) == 2 and all('"comparison": "regression"' in prompt for prompt in prompts)
    assert all("Preserve the observed entry point" in prompt for prompt in prompts)
    assert all("Use passing fixtures to bound the trigger and impact" in prompt for prompt in prompts)
    assert all('"recorded_details": {"base": {"serialized": "0"}, "head": {"serialized": 0}}' in prompt
               for prompt in prompts)
    assert check["base"] == {"status": "observed", "value": "0"}
    assert check["recorded_details"]["head"] == {"serialized": 0}
    assert "Pinned head source local@" in prompts[1]
    payload["head_revision"] = "different"
    fixtures.write_text(json.dumps(payload))
    assert cli.main(args) != 0
    assert "resolved Git base and head revisions" in capsys.readouterr().out
    assert len(prompts) == 2


@pytest.mark.parametrize("fast_first", [False, True])
def test_git_review_reserves_time_after_investigation_timeout(tmp_path, monkeypatch, capsys, fast_first):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = tmp_path / "example.py"
    source.write_text("value = 1\n")
    git("add", "example.py")
    git("commit", "-qm", "base")
    source.write_text("value = 2\n")
    git("commit", "-qam", "head")

    now = 0.0
    timeouts = []

    def post(url, *, json, timeout, **kwargs):
        nonlocal now
        timeouts.append(timeout)
        investigation = json["messages"][0]["content"].startswith("Investigate ordinary")
        if investigation and fast_first and len(timeouts) == 1:
            now += 40
            content = '{"requests":[{"kind":"read","path":"example.py","line":1}]}'
        elif investigation:
            now += timeout
            raise httpx.ReadTimeout("fixture timeout")
        else:
            content = '{"findings":[]}'
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason":"stop","message":{"content":content}}],
        })

    monkeypatch.setattr(review_api, "perf_counter", lambda: now)
    monkeypatch.setattr(review_api.httpx, "post", post)
    monkeypatch.setenv("MARSHAL_API_KEY", "fixture")
    assert cli.main([
        "review-git", str(tmp_path), "HEAD^", "HEAD", "--model", "test",
        "--base-url", "https://review.example/v1", "--review-timeout", "120",
        "--max-calls", "3",
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "complete"
    assert result["investigation"]["status"] == "degraded"
    assert result["investigation"]["calls"][-1]["timeout_phase"] == "read"
    assert timeouts == ([60, 20, 60] if fast_first else [60, 60])
    assert not result.get("provider_retries")


@pytest.mark.parametrize("with_fallback", [False, True])
def test_git_cli_reports_recovered_request_without_repeating_investigation(tmp_path, monkeypatch, capsys, with_fallback):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    source = tmp_path / "example.py"
    source.write_text("value = 1\n")
    git("add", "example.py")
    git("commit", "-qm", "base")
    source.write_text("value = 2\n")
    git("commit", "-qam", "head")

    calls = []

    def post(url, *, json, **kwargs):
        calls.append((httpx.URL(url).host, json, kwargs["headers"]["Authorization"]))
        if len(calls) == 2:
            raise httpx.ConnectTimeout("test timeout")
        content = '{"requests":[]}' if len(calls) == 1 else '{"findings":[]}'
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        })

    monkeypatch.setattr(review_api.httpx, "post", post)
    monkeypatch.setattr(review_api, "sleep", lambda _: None)
    monkeypatch.setenv("MARSHAL_API_KEY", "test-key")
    args = ["review-git", str(tmp_path), "HEAD^", "HEAD", "--model", "test",
            "--base-url", "https://review.example/v1", "--max-calls", "2"]
    if with_fallback:
        monkeypatch.setenv("MARSHAL_FALLBACK_API_KEY", "backup-key")
        args.extend(["--fallback-model", "backup", "--fallback-base-url", "https://backup.example/v1",
                     "--fallback-reasoning-effort", "low"])
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == report["investigation"]["status"] == "complete"
    assert len(calls) == 3 and calls[0] != calls[1]
    assert calls[1][1]["messages"] == calls[2][1]["messages"]
    assert calls[1][1]["max_tokens"] == calls[2][1]["max_tokens"]
    assert calls[2][0] == ("backup.example" if with_fallback else "review.example")
    assert calls[2][2] == ("Bearer backup-key" if with_fallback else "Bearer test-key")
    event, = report["provider_retries"]
    assert (event["kind"], event["status"], event["requests"]) == ("provider_timeout", "recovered", 1)
    assert event["fallback"] is with_fallback


def test_review_git_discovers_an_unchanged_caller_from_the_pinned_tree(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    caller = tmp_path / "caller.py"
    caller.write_text("from api import compute\nprint(compute(3))\nprint('unchanged result path')\n"
                      + "\n" * 30 + "# Unchanged caller source\n" * 12_000)
    provider = tmp_path / "api.py"
    provider.write_text("def compute(value):\n    return value\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    provider.write_text("def compute(value):\n    return value + 1\n")
    git("commit", "-qam", "head")
    caller.write_text("uncommitted replacement\n")
    original_git = git_review._git

    def handle_git(checkout, *args, **kwargs):
        if "grep" in args and "missing-symbol" in args:
            raise ValueError("pinned Git source objects are missing")
        return original_git(checkout, *args, **kwargs)

    monkeypatch.setattr(git_review, "_git", handle_git)

    class Model:
        name = "test"
        calls = 0

        def complete(self, system, user, max_tokens):
            self.calls += 1
            if self.calls == 1:
                assert "print(compute(3))" not in user
                return ('{"requests":[{"kind":"search","term":"compute"},'
                        '{"kind":"search","term":"compute","path":"caller.py"},'
                        '{"kind":"search","term":"missing-symbol"},{"kind":"unknown"}],'
                        '"questions":[{"file":"api.py","line":2,"question":"Does a normal call now shift the value?"},'
                        '{"file":"api.py","line":42,"question":"Should an absent line be ignored?"}]}'), {}
            if self.calls == 2:
                assert "caller.py:1:from api import compute" in user
                assert "caller.py:2:print(compute(3))" in user
                return '```json\n' + json.dumps({
                    "requests": [{"kind": "read", "path": "caller.py", "line": 2}],
                    "questions": [
                        {"file": "api.py", "line": 2, "question": "Does a normal call now shift the value?"},
                        {"file": "api.py", "line": 2, "question": "Does repeated use preserve the previous result?"},
                    ],
                }) + '\n```', {}
            assert "print(compute(3))" in user
            assert "unchanged result path" in user
            assert "uncommitted replacement" not in user
            assert "source unavailable" in user
            assert "Does a normal call now shift the value?" in user
            assert "Does repeated use preserve the previous result?" in user
            assert "Should an absent line be ignored?" not in user
            assert "An unsupported question is not a finding." in user
            return json.dumps({"findings": []}), {}

    model = Model()
    result = review_git(tmp_path, base, "HEAD", model, max_calls=3)
    assert result["status"] == "complete" and model.calls == 3
    assert result["investigation"]["source_count"] == 2
    assert result["investigation"]["base_revision"] == base
    assert result["investigation"]["calls"][0]["rejected"] == 1
    assert len(result["investigation"]["unavailable"]) == 1
    assert [row["question"] for row in result["investigation"]["questions"]] == [
        "Does repeated use preserve the previous result?",
        "Does a normal call now shift the value?",
    ]
    unscoped, scoped, *_ = result["investigation"]["lookups"]
    assert [match for match in unscoped["matches"] if match.startswith("caller.py:")] == [
        "caller.py:1:from api import compute",
    ]
    assert scoped["matches"] == ["caller.py:1:from api import compute", "caller.py:2:print(compute(3))"]


def test_review_git_infers_build_pins_for_a_changed_import(tmp_path):
    app, dependency = tmp_path / "app", tmp_path / "dependency"
    for checkout in (app, dependency):
        checkout.mkdir()

    def commit(checkout):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(checkout), *args], text=True).strip()

        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "snapshot")
        return git("rev-parse", "HEAD")

    (dependency / "engine").mkdir()
    module = dependency / "engine" / "api.py"
    module.write_text("Stable = 1\n")
    old = commit(dependency)
    subprocess.run(["git", "-C", str(dependency), "tag", "v1.0", old], check=True)
    module.write_text("Stable = 1\nFast = 2\n")
    new = commit(dependency)
    subprocess.run(["git", "-C", str(dependency), "tag", "v2.0", new], check=True)

    (app / "build.yml").write_text("engine:\n  cpu:\n    ref: v1.0\n  gpu:\n    ref: v2.0\n")
    caller = app / "run.py"
    caller.write_text("from engine.api import Stable\n")
    base = commit(app)
    caller.write_text("from engine.api import Stable, Fast\n")
    head = commit(app)

    class Model:
        name = "test"

        def complete(self, system, user, max_tokens):
            assert old in user and new in user
            assert "engine/cpu" in user
            return '{"findings":[]}', {}

    report = review_git(app, base, head, Model(), max_calls=1, dependency_sources={"engine": dependency})
    row, = report["versioned_import_candidates"]
    assert (row["profile"], row["member"], row["version"]) == ("engine/cpu", "Fast", "v1.0")
    assert row["present_members"] == ["Stable"]


def test_search_attaches_a_smaller_excerpt_when_context_is_tight(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    (tmp_path / "support.txt").write_text(("other detail " * 15 + "\n") * 12 + "release resource\n"
                                          + ("other detail " * 15 + "\n") * 12)
    changed = tmp_path / "example.txt"
    changed.write_text("before\n")
    git("add", ".")
    git("commit", "-qm", "base")
    changed.write_text("after\n")
    git("commit", "-qam", "head")
    patch = git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "HEAD^", "HEAD", "--")

    class Model:
        name = "test"

        def complete(self, system, user, max_tokens):
            if "requests array" in system:
                return '{"requests":[{"kind":"search","term":"release resource"}]}', {}
            assert "support.txt:13" in user
            assert "Pinned head source" in user
            assert "other detail" not in user
            return '{"findings":[]}', {}

    report = review_git(tmp_path, "HEAD^", "HEAD", Model(), max_calls=2,
                        max_input_chars=len(review_input(patch, "")) + 1500)
    assert report["status"] == "complete"
    assert report["investigation"]["source_count"] == 1


def test_git_review_follows_changed_local_jsx_through_pinned_barrels(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    def write(path, content):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    write("frontend/tsconfig.app.json", '''
      { // JSON with comments and trailing commas.
        "compilerOptions": {"paths": {"@ui/*": ["./src/*"],},},
      }
    ''')
    write("frontend/src/ui/index.ts", 'export * from "./generic";\nexport * from "./platform";\n')
    write("frontend/src/ui/generic/index.ts", 'export { Trigger as Wrapper } from "./Trigger";\n')
    write("frontend/src/ui/platform/index.ts", 'const Wrapper = "private symbol";\n')
    write("frontend/src/ui/generic/Trigger.tsx",
          'function Trigger({ children }) { return <>{children}</>; }\nexport { Trigger };\n')
    view = '''import { Wrapper as Focus } from "@ui/ui";
export const View = () => (
    <Focus asChild>
        <button>Open</button>
    </Focus>
);
'''
    write("frontend/src/View.tsx", view)
    git("add", ".")
    git("commit", "-qm", "base")
    write("frontend/src/View.tsx", view.replace("button", "span"))
    git("commit", "-qam", "head")
    write("frontend/src/ui/generic/Trigger.tsx", 'export const Trigger = "dirty tree";\n')

    class Model:
        name = "test"
        calls = 0

        def complete(self, system, user, max_tokens):
            self.calls += 1
            assert "dirty tree" not in user and "private symbol" not in user
            if system.startswith("Investigate"):
                context = json.loads(json.loads(user)["related_source"])
                assert context[0]["changed_components"][0]["component"] == "Focus"
                return '{"requests":[]}', {}
            assert "function Trigger({ children })" in user
            assert "actual delegated element" in user
            return '{"findings":[]}', {}

    model = Model()
    result = review_git(tmp_path, "HEAD^", "HEAD", model, max_calls=2)
    assert result["status"] == "complete" and model.calls == 2
    assert result["investigation"]["changed_components"] == [{
        "file": "frontend/src/View.tsx", "line": 3, "component": "Focus",
        "definition": "frontend/src/ui/generic/Trigger.tsx", "definition_line": 1, "delegated_element": "span",
    }]
