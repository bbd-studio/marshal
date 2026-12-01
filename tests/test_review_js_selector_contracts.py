from marshal_core.review_js_selector_contracts import js_selector_observations


def test_changed_suffix_can_conflict_with_existing_metadata():
    sources = {
        ("head", "consumer.ts"): "export const select = (name: string) => name.endsWith('scheduled');\n",
        ("base", "catalog.ts"): (
            "export const records = [\n"
            "  { id: 'dailyScheduled', categories: ['scheduled'] },\n"
            "  { id: 'calendarPoll', categories: ['scheduled'] },\n"
            "  { id: 'incoming', categories: ['immediate'] },\n"
            "];\n"
        ),
    }

    def read(side, path):
        return sources.get((side, path), "").splitlines(keepends=True)

    rows = js_selector_observations({"consumer.ts": {1: "changed_line"}}, read, lambda term: ["catalog.ts"])
    assert len(rows) == 1
    assert rows[0]["line"] == 1
    assert [item["id"] for item in rows[0]["existing_examples"]] == ["calendarPoll"]
    assert not js_selector_observations({"consumer.ts": {2: "changed_line"}}, read, lambda term: ["catalog.ts"])


def test_selector_evidence_reserves_room_in_a_dense_split_group():
    import json

    from marshal_core.review_api import review_patch
    from marshal_core.review_patch_units import review_input

    header = "diff --git a/main.ts b/main.ts\n--- a/main.ts\n+++ b/main.ts\n"
    selector = "@@ -1 +1 @@\n-old\n+name.endsWith('scheduled')\n"
    other = "@@ -10 +10 @@\n-old\n+" + "x" * 1200 + "\n"
    patch = header + selector + other

    class Model:
        name = "test"

        def complete(self, system, user, max_tokens):
            payload = json.loads(user)
            if "endsWith" in payload["patch"]:
                assert "calendarPoll" in payload["related_source"]
            return '{"findings":[]}', {}

    def evidence(unit):
        return [{"category": "scheduled", "existing_examples": [{"id": "calendarPoll"}]}] if "endsWith" in unit else []

    result = review_patch(patch, Model(), scope="hunk", lenses=("correctness",), max_calls=2,
                          max_input_chars=len(review_input(patch, "")), js_selectors_for_patch=evidence)
    assert len(result["units"]) == 2
    assert len(result["js_selector_units"]) == 1
