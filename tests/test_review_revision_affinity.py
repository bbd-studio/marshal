from difflib import unified_diff

from marshal_core.review_revision_affinity import RevisionAffinitySpec, discover_revision_affinity


def test_scan_only_reports_new_loader_calls_with_a_declared_wrong_owner():
    before = "def load(c):\n    processor(c.tokenizer)\n    audio(c.model, revision=c.tokenizer_revision)\n"
    after = ("def load(c):\n    processor(repo=c.tokenizer, revision=c.revision)\n"
             "    audio(c.model, revision=c.tokenizer_revision)\n")
    spec = RevisionAffinitySpec.model_validate({"rules": [
        {"path": "load.py", "loader": loader, "repository_parameter": "repo",
         "revisions_by_repository": {"c.tokenizer": "c.tokenizer_revision", "c.model": "c.revision"}}
        for loader in ("processor", "audio")
    ]})

    def scan(head):
        patch = "diff --git a/load.py b/load.py\n" + "".join(unified_diff(
            before.splitlines(keepends=True), head.splitlines(keepends=True), "a/load.py", "b/load.py",
        ))
        return discover_revision_affinity(
            patch, "org/model", "base", "head", spec, tracked=lambda repo, rev: ["load.py"],
            read=lambda repo, rev, path: before if rev == "base" else head,
        )

    candidates, excerpts = scan(after)
    candidate, = candidates
    assert (candidate.loader, candidate.line, candidate.repository_expression) == ("processor", 2, "c.tokenizer")
    assert (candidate.revision_owner, candidate.expected_revision) == ("c.model", "c.tokenizer_revision")
    assert excerpts[0].revision == "head" and excerpts[0].paths == ["load.py"]
    assert scan(after.replace("revision=c.revision", "revision=c.tokenizer_revision")) == ([], [])
    assert scan(after.replace("revision=c.revision", "revision=c.custom_revision")) == ([], [])
    before = "def load(c):\n    processor(\n        repo=c.model,\n        revision=c.revision,\n    )\n"
    switched, _ = scan(before.replace("repo=c.model", "repo=c.tokenizer"))
    assert len(switched) == 1 and switched[0].line == 3
