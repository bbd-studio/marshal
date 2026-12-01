"""Guard the source and diff boundaries of the in-process Pull2 observation."""

from marshal_core.review_go_pull_lifecycle import ADAPTER, PROXY
from marshal_core.review_git import review_git
from test_review_cross_repository import Capture, commit


CHANNEL = """package storepb

func (s serverAsClient) Series(ctx context.Context, in *SeriesRequest) (Store_SeriesClient, error) {
    inSrv.ctx, inSrv.cancel = context.WithCancel(ctx)
    return &inProcessClientStream{srv: inSrv}, nil
}

func (s *inProcessStream) Send(r *SeriesResponse) error {
    select {
    case <-s.ctx.Done():
        return s.ctx.Err()
    case s.recv <- r:
        return nil
    }
}
"""
PULL = """package storepb

import "iter"

func (s serverAsClient) Series(ctx context.Context, in *SeriesRequest) (Store_SeriesClient, error) {
    var srvIter iter.Seq2[*SeriesResponse, error] = func(yield func(*SeriesResponse, error) bool) {
        srv := newInProcessServer(ctx, yield)
        err := s.srv.Series(in, srv)
        if err != nil {
            yield(nil, err)
        }
    }
    clientIter, stop := iter.Pull2(srvIter)
    return newInProcessClient(ctx, clientIter, stop), nil
}
func newInProcessServer(ctx context.Context, yield func(*SeriesResponse, error) bool) *inProcessServer {
    return &inProcessServer{
        ctx: ctx,
        yield: yield,
    }
}
func (s *inProcessServer) Send(resp *SeriesResponse) error {
    s.yield(resp, nil)
    return nil
}
func newInProcessClient(ctx context.Context, next func() (*SeriesResponse, error, bool), stop func()) *inProcessClient {
    return &inProcessClient{
        ctx: ctx,
        next: next,
        stop: stop,
    }
}
func (c *inProcessClient) Recv() (*SeriesResponse, error) {
    resp, err, ok := c.next()
    if !ok {
        return nil, io.EOF
    }
    return resp, err
}
func (c *inProcessClient) CloseSend() error {
    c.stop()
    return nil
}
"""
CLOSE_SEND = "    _ = l.cl.CloseSend()\n"
PROXY_CANCEL = """package store

func newAsyncRespSet(seriesCtx context.Context) (respSet, error) {
    var cancel context.CancelFunc
    seriesCtx, cancel = context.WithCancel(seriesCtx)
    cl, err := st.Series(seriesCtx, req)
    if err != nil {
        return nil, err
    }
    return newLazyRespSet(st.String(), cancel, cl, matcher), nil
}
func newLazyRespSet(name string, closeSeries context.CancelFunc, cl storepb.Store_SeriesClient, matcher matcher) respSet {
    return &lazyRespSet{
        closeSeries: closeSeries,
        cl: cl,
    }
}
func (l *lazyRespSet) Close() {
    l.bufferedResponsesMtx.Lock()
    defer l.bufferedResponsesMtx.Unlock()
    l.closeSeries()
    l.noMoreData = true
    l.dataOrFinishEvent.Signal()
    l.shardMatcher.Close()
}
"""
PROXY_STOP = PROXY_CANCEL.replace("    l.shardMatcher.Close()\n", "    l.shardMatcher.Close()\n" + CLOSE_SEND)


def test_adapting_to_pull_requires_an_explicit_stop_on_proxy_close(tmp_path):
    repo = tmp_path / "repo"
    base = commit(repo, {PROXY: PROXY_CANCEL, ADAPTER: CHANNEL})
    changed = commit(repo, {ADAPTER: PULL})
    model = Capture()

    review = review_git(repo, base, changed, model, max_calls=1, check_native_contracts=True)

    row, = review["investigation"]["go_pull_lifecycle_observations"]
    assert row["path"] == ADAPTER and row["anchor_kind"] == "changed_line" and row["stalls"]
    assert "With no further Recv" in model.requests[0]["related_source"]

    already_stopped = commit(repo, {PROXY: PROXY_STOP, ADAPTER: CHANNEL})
    still_stopped = commit(repo, {ADAPTER: PULL})
    model = Capture()
    negative = review_git(repo, already_stopped, still_stopped, model, max_calls=1, check_native_contracts=True)
    assert "go_pull_lifecycle_observations" not in negative["investigation"]
    assert "Go iter.Pull2 early termination" not in model.requests[0]["related_source"]


def test_deleting_close_send_is_detected_and_restoring_it_is_reported_as_a_repair(tmp_path):
    repo = tmp_path / "repo"
    base = commit(repo, {PROXY: PROXY_STOP, ADAPTER: PULL})
    changed = commit(repo, {PROXY: PROXY_CANCEL})
    repaired = commit(repo, {PROXY: PROXY_STOP})

    model = Capture()
    result = review_git(repo, base, changed, model, max_calls=1, check_native_contracts=True)
    row, = result["investigation"]["go_pull_lifecycle_observations"]
    assert row["path"] == PROXY and row["anchor_kind"] == "deletion_anchor" and row["stalls"]
    assert "Go iter.Pull2 early termination" in model.requests[0]["related_source"]

    model = Capture()
    result = review_git(repo, changed, repaired, model, max_calls=1, check_native_contracts=True)
    repair, = result["go_pull_lifecycle_repairs"]
    assert repair["line"] == repair["close_send_line"] and not repair["stalls"]
    assert "Go iter.Pull2 early termination" not in model.requests[0]["related_source"]


def test_unrecognized_teardown_and_existing_stall_are_skipped(tmp_path):
    repo = tmp_path / "repo"
    base = commit(repo, {PROXY: PROXY_STOP, ADAPTER: PULL})
    after_func = PULL.replace("    return &inProcessClient{", "    context.AfterFunc(ctx, stop)\n    return &inProcessClient{")
    unknown = commit(repo, {PROXY: PROXY_CANCEL, ADAPTER: after_func})
    stalled = commit(repo, {ADAPTER: PULL})
    comment = commit(repo, {PROXY: PROXY_CANCEL.replace("    l.closeSeries()", "    l.closeSeries() // Cancel.")})

    for before, after in ((base, unknown), (stalled, comment)):
        model = Capture()
        result = review_git(repo, before, after, model, max_calls=1, check_native_contracts=True)
        assert "go_pull_lifecycle_observations" not in result["investigation"]
        assert "Go iter.Pull2 early termination" not in model.requests[0]["related_source"]
