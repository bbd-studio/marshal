import json

from marshal_core.review_api import review_patch
from marshal_core.review_node_http_contracts import node_http_observations


def test_http_contract_routes_evidence_only_to_changed_members():
    path = "src/transport.ts"
    source = [
        "import http from 'node:http';\n",
        "const unchanged = res.headersSent;\n",
        "const ready = res.headersSent;\n",
    ]
    facts = node_http_observations({path: {2: "context_line", 3: "changed_line"}},
                                   lambda side, name: source)
    assert facts == [{"file": path, "line": 3, "property": "headersSent"}]
    assert not node_http_observations({path: {3: "changed_line"}},
                                      lambda side, name: source[1:])


def test_split_inventory_lists_implementation_in_other_review_units():
    def section(file, text):
        return f"diff --git a/{file} b/{file}\n--- /dev/null\n+++ b/{file}\n@@ -0,0 +1 @@\n+{text}\n"

    patch = (section("src/worker.ts", "export const worker = " + repr("a" * 1500))
             + section("test/worker.test.ts", "const input = " + repr("b" * 1500)))

    class Model:
        name = "test"

        def complete(self, system, user, max_tokens):
            value = json.loads(user)
            if "test/worker.test.ts" in value["patch"]:
                assert "src/worker.ts" in value["related_source"]
                assert "a" * 1500 not in value["related_source"]
            return '{"findings":[]}', {}

    result = review_patch(patch, Model(), scope="hunk", max_input_chars=2400, max_calls=4,
                          lenses=("correctness",), include_split_change_inventory=True)
    assert len(result["units"]) == len(result["split_change_inventory"]) == 2
