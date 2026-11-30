from marshal_core.review_js_promise_identity import js_promise_identity_observations


def test_promise_identity_follows_a_new_local_constructor_into_its_delegate():
    module = """export class Completion {
  private entries: Set<Promise<unknown>> = new Set()
  public register = (work: Promise<unknown>): void => {
    const cleanup = () => {
      this.entries.delete(work)
    }
    this.entries.add(work.then(cleanup, cleanup))
  }
}
export class Once {
  constructor() {
    this.completion = new Completion()
  }
  public register = (work: Promise<unknown>): void => {
    return this.completion.register(work)
  }
}
"""
    caller = """import { Once as Trigger } from './completion'
function setup() {
  const tracker = new Trigger()
  return tracker.register
}
"""

    def observations(code, importer=caller):
        files = {"server/main.ts": importer, "server/completion.ts": code}
        return js_promise_identity_observations(
            {"server/main.ts": {3: "changed_line"}},
            lambda side, path: files.get(path, "").splitlines(keepends=True),
        )

    row, = observations(module)
    assert row["constructor"] == "Once" and row["class"] == "Completion"
    assert (row["activation_line"], row["add_line"], row["delete_line"]) == (3, 7, 5)
    assert observations(module.replace("this.entries.add(work.then(cleanup, cleanup))", "this.entries.add(work)")) == []
    assert observations(module.replace("this.entries.delete(work)", "this.other.delete(work)")) == []
    assert observations("const Set = OurSet\n" + module) == []
    assert observations(module, caller.replace("return tracker.register", "return undefined")) == []
