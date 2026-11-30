import json
import subprocess

from marshal_core.review_api import review_patch
from marshal_core.review_css_contracts import css_contracts
from marshal_core.review_git import review_git
from marshal_core.review_patch_units import review_input


def _patch(path, old, new):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{old}\n+{new}\n"


def test_contracts_match_changed_layout_constructs_in_style_sources():
    sizing = _patch("list.tsx", '  width: "auto",', '  width: "fit-content",')
    selector = _patch("panel.ts", "  '&-zero-width': {", "  [`${componentCls}-zero-width`]: {")
    assert css_contracts(sizing + selector) == ["intrinsic_width_wrap", "nested_selector_match"]
    assert css_contracts(sizing.replace("list.tsx", "doc.md")) == []
    assert css_contracts(selector.replace("componentCls}-zero-width", "componentCls}-other")) == []
    assert css_contracts(_patch("styles.css", "  width: fit-content;", "  width: auto;")) == []


class _Model:
    name = "offline"

    def __init__(self):
        self.inputs = []

    def complete(self, system, user, max_tokens):
        self.inputs.append(json.loads(user))
        return '{"findings":[]}', {}


def test_css_contract_attachment_respects_the_opt_in_and_input_limit():
    patch = _patch("list.css", "  width: auto;", "  width: fit-content;")
    plain = _Model()
    plain_report = review_patch(patch, plain, lenses=("correctness",))
    assert plain.inputs[0]["related_source"] == "" and "css_contracts" not in plain_report
    constrained = _Model()
    report = review_patch(patch, constrained, lenses=("correctness",), check_css_contracts=True,
                          max_input_chars=len(review_input(patch, "")))
    assert report["css_contracts"] == [] and constrained.inputs[0]["related_source"] == ""


def test_git_review_provides_the_observation_to_the_final_review(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    source = tmp_path / "list.css"
    source.write_text("ul {\n  width: auto;\n}\n")
    git("add", ".")
    git("commit", "-qm", "base")
    source.write_text("ul {\n  width: fit-content;\n}\n")
    git("commit", "-qam", "head")

    model = _Model()
    result = review_git(tmp_path, "HEAD^", "HEAD", model, max_calls=1, check_css_contracts=True)
    assert result["status"] == "complete"
    assert result["css_contracts"] == [{"unit": 1, "contracts": ["intrinsic_width_wrap"]}]
    assert len(model.inputs) == 1
    assert "Independent Chromium 151 fixture" in model.inputs[0]["related_source"]
    assert "+  width: fit-content;" in model.inputs[0]["patch"]
