"""Trace early proxy close through the Go in-process store adapter."""

import re

from marshal_core.review_go_map_state import _line_at, _masked


PROXY = "pkg/store/proxy_merge.go"
ADAPTER = "pkg/store/storepb/inprocess.go"


def _block(source, signature):
    return re.search(rf"^func {signature}[^{{]*\{{(?P<body>.*?)^\}}", source, re.MULTILINE | re.DOTALL)


def _has(block, pattern):
    return block is not None and re.search(pattern, block["body"]) is not None


def _match_line(source, block, pattern):
    match = re.search(pattern, block["body"])
    return _line_at(source, block.start("body") + match.start())


def _proxy_route(source):
    init = _block(source, r"newAsyncRespSet\(")
    constructor = _block(source, r"newLazyRespSet\(")
    close = _block(source, r"\(l \*lazyRespSet\) Close\(")
    if init is None or close is None or constructor is None:
        return None
    cancel = re.search(r"\bseriesCtx, (\w+) = context\.WithCancel\(seriesCtx\)", init["body"])
    if not cancel:
        return None
    if not (
        _has(init, r"\bcl, err := st\.Series\(seriesCtx, req\)")
        and _has(init, rf"\breturn newLazyRespSet\([\s\S]*?\b{cancel[1]},\s*cl,")
        and _has(constructor, r"\bcloseSeries:\s*closeSeries,")
    ):
        return None

    # Recognize the exact teardown sequence so an unrelated helper or branch
    # cannot silently stand in for either cancellation or iterator shutdown.
    cleanup = re.fullmatch(
        r"\s*l\.bufferedResponsesMtx\.Lock\(\)\s+"
        r"defer l\.bufferedResponsesMtx\.Unlock\(\)\s+"
        r"l\.closeSeries\(\)\s+l\.noMoreData = true\s+"
        r"l\.dataOrFinishEvent\.Signal\(\)\s+l\.shardMatcher\.Close\(\)\s*"
        r"(?P<stop>_ = l\.cl\.CloseSend\(\))?\s*",
        close["body"],
    )
    if cleanup is None or (cleanup["stop"] and not _has(constructor, r"\bcl:\s*cl,")):
        return None
    line = _match_line(source, close, r"l\.closeSeries\(\)")
    stop_line = _match_line(source, close, r"_ = l\.cl\.CloseSend\(\)") if cleanup["stop"] else None
    return line, stop_line, _match_line(source, close, r"l\.shardMatcher\.Close\(\)") + 1


def _adapter_route(source):
    series = _block(source, r"\(s serverAsClient\) Series\(")
    if _has(series, r"inSrv\.ctx, inSrv\.cancel = context\.WithCancel\(ctx\)") and _has(
        _block(source, r"\(s \*inProcessStream\) Send\("), r"case <-s\.ctx\.Done\(\):\s*return s\.ctx\.Err\(\)",
    ):
        return "channel", None
    pull = r"\bclientIter, stop := iter\.Pull2\(srvIter\)"
    if not (
        _has(series, pull + r"\s+return newInProcessClient\(ctx, clientIter, stop\), nil\s*$")
        and _has(series, r"\bsrv := newInProcessServer\(ctx, yield\)\s+err := s\.srv\.Series\(in, srv\)")
        and _has(_block(source, r"newInProcessServer\("), r"\byield:\s*yield,")
        and _has(_block(source, r"newInProcessClient\("), r"\bstop:\s*stop,")
        and _has(_block(source, r"\(c \*inProcessClient\) Recv\("), r"^\s*resp, err, ok := c\.next\(\)")
        and _has(_block(source, r"\(s \*inProcessServer\) Send\("), r"^\s*s\.yield\(resp, nil\)\s+return nil\s*$")
        and _has(_block(source, r"\(c \*inProcessClient\) CloseSend\("), r"^\s*c\.stop\(\)\s+return nil\s*$")
        and not re.search(r"(?:\bAfterFunc\b|\.stop\s*=(?!=))", source)
    ):
        return None
    return "pull", _match_line(source, series, pull)


def pull_lifecycle_observations(locations, read, *, deletion_anchors):
    if PROXY not in locations and ADAPTER not in locations:
        return []
    before_proxy, after_proxy = (_proxy_route(_masked("".join(read(side, PROXY)))) for side in ("base", "head"))
    before_adapter, after_adapter = (_adapter_route(_masked("".join(read(side, ADAPTER)))) for side in ("base", "head"))
    if not all((before_proxy, after_proxy, before_adapter, after_adapter)):
        return []
    before_stalled = before_adapter[0] == "pull" and before_proxy[1] is None
    after_stalled = after_adapter[0] == "pull" and after_proxy[1] is None
    if before_stalled == after_stalled:
        return []

    close_line, stop_line, stop_deletion_anchor = after_proxy
    pull_line = after_adapter[1]
    for path, line, kind in (
        (ADAPTER, pull_line, "changed_line"),
        (PROXY, stop_line, "changed_line"),
        (PROXY, stop_deletion_anchor, "deletion_anchor"),
    ):
        if line is None:
            continue
        changed = (locations.get(path, {}).get(line) == kind if kind == "changed_line"
                   else line in deletion_anchors.get(path, ()))
        if changed:
            return [{
                "path": path, "line": line, "anchor_kind": kind, "stalls": after_stalled,
                "adapter_path": ADAPTER, "pull_line": pull_line, "proxy_path": PROXY,
                "cancel_line": close_line, "close_send_line": stop_line,
            }]
    return []


def pull_lifecycle_guidance(rows):
    return "\n".join(
        f"Go iter.Pull2 early termination, {row['adapter_path']}:{row['pull_line']} "
        f"({row['proxy_path']}:{row['cancel_line']} closes the lazy response set). "
        "For an in-process stream, consume one response and then close the proxy response set. "
        "The close only cancels the request context. Send is suspended inside yield, and the "
        "Pull2 stop callback is only invoked by an explicit client CloseSend on this early-close path. "
        "With no further Recv, the producer can remain suspended after proxy close. Draining to EOF or calling CloseSend "
        "after the first read releases it. These observations concern a completed first Recv."
        for row in rows
    )
