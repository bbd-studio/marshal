from marshal_core.review_git_stdlib_probes import selector_lifecycle_guidance
from marshal_core.review_python_selector_lifecycle import selector_lifecycle_observations


def test_selector_lifecycle_follows_inherited_factory_and_skips_explicit_break():
    path = "sdk-layer/src/demo/worker.py"
    source = """import selectors as events
import attrs

class Worker:
    ready: events.BaseSelector = attrs.field(factory=events.DefaultSelector)

    def cleanup(self):
        self.ready.close()

    def poll(self):
        self.ready.select(timeout=0)

class Supervisor(Worker):
    def run(self):
        while self.unread:
            self.poll()
            if self.force:
                self.cleanup()
"""

    def observe(text, tracked=()):
        return selector_lifecycle_observations(
            {path: {17: "changed_line"}}, set(tracked), lambda side, filename: text.splitlines(keepends=True),
        )

    row, = observe(source)
    assert row["factory_line"] == 5 and row["close_line"] == 8 and row["poll_line"] == 11
    assert row["loop_condition"] == "self.unread"
    assert row["loop_method"] == "Supervisor.run"
    assert "loop_method" not in selector_lifecycle_guidance([row])
    assert observe(source + "                break\n") == []
    assert observe(source, ["other/selectors.py"]) == []
    assert observe(source.replace("    def run(self):", "    def poll(self):\n        pass\n    def run(self):")) == []


def test_selector_registration_data_tracks_tuple_return_without_nested_callback_returns():
    feature = """import attrs
import selectors

def handlers(on_close):
    def callback(stream):
        return True
    return callback, on_close

class Runner:
    selected: selectors.BaseSelector = attrs.field(factory=selectors.DefaultSelector)

    def setup(self, stream):
        self.selected.register(stream, selectors.EVENT_READ, handlers(self.cleanup))

    def cleanup(self):
        self.selected.close()

    def poll(self):
        events = self.selected.select(timeout=0)
        for key, mask in events:
            handler, on_close = key.data

    def run(self):
        while self.active:
            self.poll()
            self.cleanup()
"""
    path = "runner.py"

    def observe(source):
        close = next(i for i, line in enumerate(source.splitlines(), 1) if "self.selected.close()" in line)
        return selector_lifecycle_observations(
            {path: {close: "changed_line"}}, {path}, lambda side, filename: source.splitlines(keepends=True),
        )

    row, = observe(feature)
    assert row["registration_data"] == [{
        "registration_line": 13, "factory": "handlers", "return_line": 7,
        "tuple_size": 2, "return_expression": "(callback, on_close)",
    }]
    assert row["unpacked_data"] == {"line": 21, "expression": "handler, on_close = key.data"}
    generated, = observe(feature.replace("    return callback, on_close", "    yield callback\n    return callback, on_close"))
    assert "registration_data" not in generated
