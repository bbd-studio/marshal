"""Trace bucket reader cleanup when the merge loop stops at the query limit."""

import re

from marshal_core.review_go_map_state import _line_at, _masked
from marshal_core.review_go_pull_lifecycle import PROXY, _block, _has


BUCKET = "pkg/store/bucket.go"
TREE = "pkg/losertree/tree.go"
_DIRECT_MERGE = r"set := NewResponseDeduplicator\(NewProxyResponseLoserTree\(respSets\.\.\.\)\)"
_BOUND_MERGE = (
    r"(?P<tree>\w+) := NewProxyResponseLoserTree\(respSets\.\.\.\)\s+"
    r"(?P<guard>defer (?P=tree)\.Close\(\)\s+)?set := NewResponseDeduplicator\((?P=tree)\)"
)
_LIMIT = r"i := 0\s+for set\.Next\(\) \{\s+i\+\+\s+if req\.Limit > 0 && i > int\(req\.Limit\) \{\s+break\s+\}"
_CLIENT = (
    r"blockClient := newBlockSeriesClient\([^;{}]*?^\s*\)\n"
    r"(?P<cleanup>\s*(?:defer blockClient\.Close\(\))?\s*)\bg\.Go\(func\(\) error"
)


def _series_route(source):
    series = _block(source, r"\(s \*BucketStore\) Series\(")
    if series is None:
        return None
    body = series["body"]
    client = re.search(_CLIENT, body, re.MULTILINE)
    merge = re.search(rf"(?:{_DIRECT_MERGE}|{_BOUND_MERGE})\s+{_LIMIT}", body)
    if not client or not merge:
        return None
    if not _has(series, r"resp = newLazyRespSet\([\s\S]*?\bonClose,\s+blockClient,") or not _has(
        series, r"respSets = append\(respSets, resp\)",
    ):
        return None

    has_client_defer = "defer" in client["cleanup"]
    if not has_client_defer and re.search(r"\bblockClient\.(?:Close|CloseSend)\(", body):
        return None
    if not merge["guard"]:
        close_targets = f"set|resp|{re.escape(merge['tree'])}" if merge["tree"] else "set|resp"
        if re.search(rf"\b(?:{close_targets})\.Close\(\)|\brange respSets\b", body):
            return None

    offset = series.start("body")
    return {
        "protected": has_client_defer or bool(merge["guard"]),
        "client_end": _line_at(source, offset + client.start("cleanup")),
        "worker_start": _line_at(source, offset + client.end()),
        "merge_start": _line_at(source, offset + merge.start()),
        "limit_line": _line_at(source, offset + body.index("if req.Limit >", merge.start())),
    }


def _exhaustion_closes(bucket, proxy, tree):
    return (
        _has(_block(proxy, r"NewProxyResponseLoserTree\("), r"less, func\(s respSet\) \{\s*s\.Close\(\)")
        and _has(_block(proxy, r"newLazyRespSet\("), r"\bcl:\s*cl,")
        and _has(_block(proxy, r"\(l \*lazyRespSet\) Close\("), r"\bl\.cl\.CloseSend\(\)")
        and _has(_block(bucket, r"\(b \*blockSeriesClient\) CloseSend\("), r"^\s*b\.Close\(\)\s+return nil\s*$")
        and _has(_block(tree, r"\(t \*Tree\[E, S\]\) moveNext\("),
                 r"if n\.items\.Next\(\) \{\s*n\.value = t\.at\(n\.items\)\s*return true\s*\}\s*t\.close\(n\.items\)")
    )


def bucket_cleanup_observations(locations, read, *, deletion_anchors):
    if BUCKET not in locations:
        return []
    base, head = (_masked("".join(read(side, BUCKET))) for side in ("base", "head"))
    before, after = _series_route(base), _series_route(head)
    if before is None or after is None or before["protected"] == after["protected"]:
        return []
    unprotected_side, bucket = ("base", base) if after["protected"] else ("head", head)
    if not _exhaustion_closes(bucket, *(_masked("".join(read(unprotected_side, p))) for p in (PROXY, TREE))):
        return []

    changed = locations[BUCKET]
    deleted = deletion_anchors.get(BUCKET, ())
    anchors = range(after["client_end"], after["worker_start"] + 1)
    merge_lines = range(after["merge_start"], after["limit_line"] + 1)
    candidates = [(line, "deletion_anchor") for line in anchors if line in deleted]
    candidates.extend((line, "changed_line") for line in merge_lines if changed.get(line) == "changed_line")
    candidates.extend((line, "deletion_anchor") for line in merge_lines if line in deleted)
    if candidates:
        line, kind = candidates[0]
        return [{"path": BUCKET, "line": line, "anchor_kind": kind, "leaks": not after["protected"],
                 "limit_line": after["limit_line"], "merge_line": after["merge_start"]}]
    return []


def bucket_cleanup_guidance(rows):
    return "\n".join(
        f"Go bucket merge reader lifetime, {row['path']}:{row['limit_line']}. "
        "The loser tree calls response-set Close on exhaustion, and CloseSend closes its block client. "
        "A positive series limit can break the merge before every sequence is exhausted, with no remaining "
        "caller cleanup. In the local no-chunks control with four blocks, each contributing at most one "
        "row under limit 1, the query returns one row but closes only two clients. Draining all blocks "
        "closes every client. Scope the finding to early termination."
        for row in rows
    )
