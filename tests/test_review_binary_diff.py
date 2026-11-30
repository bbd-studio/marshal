from hashlib import sha256
import json
import subprocess

import pytest

from marshal_core.review_api import review_patch
from marshal_core.review_binary_diff import BinaryHeader, binary_header_request, original_request_patch
from marshal_core.review_git import review_git
from marshal_core.review_patch_units import review_input


TEXT = "diff --git a/run.py b/run.py\n--- a/run.py\n+++ b/run.py\n@@ -1 +1 @@\n-old=1\n+new=1\n"
OPAQUE = "diff --git a/data.bin b/data.bin\nGIT binary patch\nliteral 1\nAA\n"


def _patch():
    directory = "tests/pages/snapshots/chromium"
    return (BinaryHeader(0, f"{directory}/name one.png", "12ab..34cd 100644").render() + TEXT
            + BinaryHeader(2, f"{directory}/added.png", "0000..345a", "new file mode 100644").render()
            + OPAQUE
            + BinaryHeader(4, f"{directory}/deleted.png", "12ab..0000", "deleted file mode 100644").render())


def test_binary_inventory_round_trip_preserves_all_headers_and_text():
    patch = _patch()
    encoded, count = binary_header_request(patch, "context")
    payload = json.loads(encoded)
    assert count == 3 and payload["patch"] == TEXT + OPAQUE
    assert payload["related_source"] == "context"
    assert original_request_patch(payload) == patch
    assert original_request_patch({"patch": patch}) == patch
    payload["binary_header_inventory"]["rows"][0][1] = "not-the-same-file.png"
    with pytest.raises(ValueError, match="does not restore"):
        original_request_patch(payload)


def test_compact_review_preserves_original_patch_and_digest():
    class Model:
        name = "offline"

        def complete(self, system, user, max_tokens):
            self.payload = json.loads(user)
            return '{"findings":[]}', {}

    patch = _patch()
    full, compact = Model(), Model()
    before = review_patch(patch, full, lenses=("correctness",), context="context")
    after = review_patch(patch, compact, lenses=("correctness",), context="context", compact_binary_headers=True)
    assert "binary_header_inventory" not in full.payload
    assert after["status"] == "complete"
    assert after["units"] == before["units"] == [sha256(patch.encode()).hexdigest()]
    assert after["patch_sha256"] == before["patch_sha256"]
    assert after["compacted_binary_headers"] == [{"unit": 1, "headers": 3}]
    assert original_request_patch(compact.payload) == patch

    small = Model()
    short_patch = BinaryHeader(0, "a.png", "12..34 100644").render()
    result = review_patch(short_patch, small, lenses=("correctness",), compact_binary_headers=True)
    assert result["compacted_binary_headers"] == []
    assert small.payload["patch"] == short_patch


def test_git_admits_compressed_patch_to_the_normal_investigation(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    images = tmp_path / "tests" / "screenshot-baselines-for-review"
    images.mkdir(parents=True)
    paths = [images / f"layout-page-with-panel-{index:02d}.png" for index in range(12)]
    for path in paths:
        path.write_bytes(b"\x00before")
    style = tmp_path / "list.css"
    style.write_text("ul {\n  width: auto;\n}\n")
    git("add", ".")
    git("commit", "-qm", "base")
    for path in paths:
        path.write_bytes(b"\x00after")
    style.write_text("ul {\n  width: fit-content;\n}\n")
    git("commit", "-qam", "head")
    original = git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "HEAD^", "HEAD", "--")
    limit = len(review_input(original, "")) - 100

    class Model:
        name = "offline"

        def __init__(self):
            self.requests = []

        def complete(self, system, user, max_tokens):
            assert len(user) <= limit
            self.requests.append(json.loads(user))
            if system.startswith("Investigate"):
                return '{"requests":[{"kind":"read","path":"list.css","line":2,"side":"head"}]}', {}
            return '{"findings":[]}', {}

    model = Model()
    with pytest.raises(ValueError, match="configured character limit"):
        review_git(tmp_path, "HEAD^", "HEAD", model, max_calls=2, max_input_chars=limit)
    assert model.requests == []
    result = review_git(tmp_path, "HEAD^", "HEAD", model, max_calls=2, max_input_chars=limit,
                        check_css_contracts=True, compact_binary_headers=True)
    assert len(model.requests) == 2 and all(original_request_patch(p) == original for p in model.requests)
    assert result["investigation"]["mode"] == "full_patch_compact"
    assert result["investigation"]["source_count"] == 1
    assert result["css_contracts"] == [{"unit": 1, "contracts": ["intrinsic_width_wrap"]}]
    assert result["compacted_binary_headers"] == [{"unit": 1, "headers": 12}]
