from marshal_core.review_go_map_state import go_map_state_observations


def test_map_copy_evidence_requires_value_map_and_value_field():
    source = """
type State struct {
    count int
}
type Worker struct {
    state State
}
type Controller struct {
    threads map[string]Worker
}
func (c *Controller) run(key string) {
    item, ok := c.threads[key]
    if ok {
        update(&item.state)
    }
}
"""
    locations = {"worker.go": {3: "changed_line"}}

    def observations(text):
        return go_map_state_observations(locations, lambda side, path: text.splitlines(keepends=True))

    row, = observations(source)
    assert row["lookup"] == "item, ok := c.threads[key]"
    assert row["call"] == "update(&item.state)"
    assert (row["map_value_type"], row["field_type"]) == ("Worker", "State")
    for variant in (
        source.replace("map[string]Worker", "map[string]*Worker"),
        source.replace("state State", "state *State"),
        source.replace("update(&item.state)", "// update(&item.state)"),
        source.replace("if ok {", "item = Worker{}\n    if ok {"),
        source.replace("item, ok :=", "c = &Controller{}\n    item, ok :="),
        source.replace("    item, ok := c.threads[key]", "    if true {\n        item, ok := c.threads[key]\n    }"),
    ):
        assert observations(variant) == []


def test_map_copy_evidence_keeps_matching_writeback_and_its_removal():
    base = """type State struct {
    count int
}
type Job struct {
    state State
}
type Queue struct {
    jobs map[string]Job
}
func (q *Queue) tick() {
    job := q.jobs["primary"]
    update(&job.state)
    q.jobs["primary"] = job
}
"""
    target = '    q.jobs["primary"] = job\n'
    path = "jobs.go"

    def observations(head, *, changed=(), deleted=()):
        return go_map_state_observations(
            {path: {line: "changed_line" for line in changed}},
            lambda side, _: (base if side == "base" else head).splitlines(keepends=True),
            deletion_anchors={path: deleted},
        )

    row, = observations(base, changed=(13,))
    assert row["writeback"] == {"line": 13, "assignment": target.strip()}
    row, = observations(base.replace(target, ""), deleted=(13,))
    assert row["base_writeback"] == {"line": 13, "assignment": target.strip()}
    assert "writeback" not in row
    row, = observations(base.replace(target, '    q.jobs["backup"] = job\n'), changed=(12,))
    assert "writeback" not in row
