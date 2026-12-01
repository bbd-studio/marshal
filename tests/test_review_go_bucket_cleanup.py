"""Exercise the early-break observation from the public Git review entry point."""

from marshal_core.review_git import review_git
from marshal_core.review_go_bucket_cleanup import BUCKET, PROXY, TREE
from test_review_cross_repository import Capture, commit


BUCKET_SOURCE = """package store
func (s *BucketStore) Series(req *SeriesRequest) error {
    var respSets []respSet
    for _, block := range blocks {
        blockClient := newBlockSeriesClient(
            block,
        )
        g.Go(func() error {
            var resp respSet
            resp = newLazyRespSet(
                block,
                onClose,
                blockClient,
            )
            respSets = append(respSets, resp)
            return nil
        })
    }
    active := NewProxyResponseLoserTree(respSets...)
    set := NewResponseDeduplicator(active)
    i := 0
    for set.Next() {
        i++
        if req.Limit > 0 && i > int(req.Limit) {
            break
        }
        deliver(set.At())
    }
    return nil
}

func (b *blockSeriesClient) CloseSend() error {
    b.Close()
    return nil
}
"""
PROXY_SOURCE = """package store
func NewProxyResponseLoserTree(sets ...respSet) *Tree {
    return New(sets, at, less, func(s respSet) {
        s.Close()
    })
}

func newLazyRespSet(block Block, onClose func(), cl Client) respSet {
    return &lazyRespSet{
        cl: cl,
    }
}

func (l *lazyRespSet) Close() {
    _ = l.cl.CloseSend()
}
"""
TREE_SOURCE = """package losertree
func (t *Tree[E, S]) moveNext(index int) bool {
    n := &t.nodes[index]
    if n.items.Next() {
        n.value = t.at(n.items)
        return true
    }
    t.close(n.items)
    return false
}
"""
GUARDED = BUCKET_SOURCE.replace("    set := NewResponseDeduplicator(active)",
                                "    defer active.Close()\n    set := NewResponseDeduplicator(active)")


def test_bucket_cleanup_has_evidence_at_deletion_and_records_repair(tmp_path):
    repo = tmp_path / "repo"
    base = commit(repo, {BUCKET: GUARDED, PROXY: PROXY_SOURCE, TREE: TREE_SOURCE})
    changed = commit(repo, {BUCKET: BUCKET_SOURCE})
    repaired = commit(repo, {BUCKET: GUARDED})
    model = Capture()

    report = review_git(repo, base, changed, model, max_calls=1, check_native_contracts=True)

    row, = report["investigation"]["go_bucket_cleanup_observations"]
    assert row["anchor_kind"] == "deletion_anchor" and row["leaks"]
    assert "Draining all blocks closes every client" in model.requests[0]["related_source"]

    model = Capture()
    report = review_git(repo, changed, repaired, model, max_calls=1, check_native_contracts=True)
    repair, = report["go_bucket_cleanup_repairs"]
    assert not repair["leaks"] and repair["anchor_kind"] == "changed_line"
    assert "Go bucket merge reader lifetime" not in model.requests[0]["related_source"]


def test_bucket_cleanup_is_scoped_to_known_close_chain_and_optional_flag(tmp_path):
    repo = tmp_path / "repo"
    base = commit(repo, {BUCKET: GUARDED, PROXY: PROXY_SOURCE, TREE: TREE_SOURCE})
    changed = commit(repo, {BUCKET: BUCKET_SOURCE})
    replaced = commit(repo, {BUCKET: BUCKET_SOURCE.replace("    return nil\n}", "    active.Close()\n    return nil\n}", 1)})
    unknown = commit(repo, {BUCKET: BUCKET_SOURCE, TREE: TREE_SOURCE.replace("t.close(n.items)", "other(n)")})

    for head, flag in ((changed, False), (replaced, True), (unknown, True)):
        model = Capture()
        report = review_git(repo, base, head, model, max_calls=1, check_native_contracts=flag)
        assert "go_bucket_cleanup_observations" not in report["investigation"]
        assert "Go bucket merge reader lifetime" not in model.requests[0]["related_source"]


def test_bucket_cleanup_is_routed_to_the_deletion_group(tmp_path):
    repo = tmp_path / "repo"
    base = commit(repo, {
        BUCKET: GUARDED, PROXY: PROXY_SOURCE, TREE: TREE_SOURCE, "docs/readme.md": "before\n",
    })
    changed = commit(repo, {BUCKET: BUCKET_SOURCE, "docs/readme.md": "after " + "x" * 660 + "\n"})
    model = Capture(limit=970)
    report = review_git(repo, base, changed, model, max_calls=2, max_input_chars=970,
                        split_large_patch=True, check_native_contracts=True)

    unit, = report["go_bucket_cleanup_units"]
    assert unit["observations"][0]["anchor_kind"] == "deletion_anchor"
    routed = [request for request in model.requests if "Go bucket merge reader lifetime" in request["related_source"]]
    request, = routed
    assert "-    defer active.Close()" in request["patch"]
    assert "docs/readme.md" not in request["patch"]
