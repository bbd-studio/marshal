"""Fixed pure standard-library examples runnable with an isolated interpreter."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
import gc
import http.client
import io
import json
import math
import platform
import selectors
import sys


def _seconds(value):
    return timedelta(seconds=value)


def _defaultdict_from_arguments(arguments):
    return defaultdict(*arguments)


def _bytesio_eof(close_at_eof):
    stream = io.BytesIO(b"abc")
    first = stream.read(8)
    if close_at_eof:
        stream.close()
    try:
        second = repr(stream.read())
    except ValueError:
        second = "ValueError"
    return {"first": repr(first), "second": second, "closed": stream.closed}


class _MemorySocket:
    def makefile(self, mode):
        return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc")


def _http_response_eof(amount):
    response = http.client.HTTPResponse(_MemorySocket())
    response.begin()
    try:
        first = response.read(amount)
        released = response.fp is None
        return {"first": repr(first), "fp_released": released, "second": repr(response.read())}
    finally:
        response.close()


def _selector_poll(close_first):
    with selectors.DefaultSelector() as selector:
        if close_first:
            selector.close()
        outcome = {"backend": type(selector).__name__}
        try:
            outcome["ready"] = len(selector.select(timeout=0))
        except (OSError, ValueError) as error:
            outcome["raised"] = type(error).__name__
        return outcome


def _text_wrapper_ownership(operation):
    buffer = io.BytesIO()
    with io.TextIOWrapper(buffer, encoding="utf-8") as original:
        second = io.TextIOWrapper(original.buffer, encoding="utf-8")
        second.write("first")
        if operation == "detach":
            second.detach()
        elif operation == "close":
            second.close()
        del second
        if operation == "finalize":
            gc.collect()
        try:
            original.write("second")
            original.flush()
        except ValueError:
            return {"buffer_closed": buffer.closed, "original_can_write": False}
        return {"buffer_closed": buffer.closed, "original_can_write": True}


# The functions and inputs are authored here. Source only selects a row.
# Never import a project module, evaluate a project expression, or call a project object.
_CASES = {
    "selectors.DefaultSelector": (_selector_poll, (("select(timeout=0)", False), ("close(), then select(timeout=0)", True))),
    "io.BytesIO": (_bytesio_eof, (("read(8), then read() at EOF", False), ("read(8), close(), then read()", True))),
    "http.client.HTTPResponse": (_http_response_eof, (
        ("Content-Length 3: read(3), then read()", 3),
        ("Content-Length 3: read(8), then read()", 8),
        ("Content-Length 3: read(), then read()", None),
    )),
    "io.TextIOWrapper": (_text_wrapper_ownership, (
        ("second wrapper over original.buffer: close()", "close"),
        ("second wrapper over original.buffer: release and collect", "finalize"),
        ("second wrapper over original.buffer: detach()", "detach"),
    )),
    "collections.defaultdict": (_defaultdict_from_arguments, (
        ('pairs=[("seen", 3)]; defaultdict(pairs)', ([("seen", 3)],)),
        ('pairs=[("seen", 3)]; defaultdict(None, pairs)', (None, [("seen", 3)])),
    )),
    "decimal.Decimal.from_float": (Decimal.from_float, (
        ("1", 1), ("2**53 + 1", 2**53 + 1), ("10**400", 10**400), ("True", True), ('"1"', "1"),
    )),
    "math.isfinite": (math.isfinite, (("1", 1), ('Decimal("1.5")', Decimal("1.5")), ("None", None))),
    "datetime.datetime.fromisoformat": (datetime.fromisoformat, (
        ('"2024-01-02T03:04:05Z"', "2024-01-02T03:04:05Z"),
        ('"2024-01-02T03:04:05.12+00:00"', "2024-01-02T03:04:05.12+00:00"),
        ('"2024-01-02"', "2024-01-02"),
        ('b"2024-01-02"', b"2024-01-02"),
    )),
    "datetime.date.fromisoformat": (date.fromisoformat, (
        ('"2024-01-02T03:04:05.12+00:00"', "2024-01-02T03:04:05.12+00:00"),
        ('"2024-01-02"', "2024-01-02"),
        ('"20240102"', "20240102"),
        ('"2024-02-30"', "2024-02-30"),
    )),
    "datetime.timedelta": (_seconds, (
        ("seconds=1.25", 1.25), ("seconds=float('nan')", float("nan")),
        ("seconds=float('inf')", float("inf")),
    )),
    "json.loads": (json.loads, (('"null"', "null"), ('b"null"', b"null"), ("None", None))),
}


@lru_cache(maxsize=len(_CASES))
def measure(api):
    function, cases = _CASES[api]
    observations = []
    for label, value in cases:
        try:
            result = function(value)
        except (ValueError, TypeError, OverflowError) as error:
            observations.append({"argument": label, "raised": type(error).__name__})
        else:
            row = {"argument": label, "returned": repr(result), "type": type(result).__name__}
            if type(value) is int and isinstance(result, Decimal):
                row["equals_integer_argument"] = result == value
            if len(row["returned"]) > 120:
                row["returned"] = row["returned"][:110] + "…"
                row["representation_truncated"] = True
            observations.append(row)
    return observations


def probe(apis):
    return {"runtime": f"{platform.python_implementation()} {platform.python_version()}",
            "results": {api: measure(api) for api in apis}}


def selector_lifecycle_guidance(rows):
    locations = [{key: value for key, value in row.items() if key != "loop_method"} for row in rows]
    registration = (
        "The listed registration factories use tuples of the recorded size on normal return. "
        "Compare those payloads with the actual selector-entry unpacking.\n"
    ) if any("registration_data" in row for row in rows) else ""
    return (
        "Measured Python selector lifecycle. Check the actual selector backend and whether the "
        "loop condition can remain true after cleanup closes the selector.\n"
        + registration
        + json.dumps({"locations": locations, "standalone": probe(["selectors.DefaultSelector"])}, ensure_ascii=False)
    )


def selector_lifecycle_variants(rows):
    yield rows
    if any("registration_data" in row for row in rows):
        yield [{key: value for key, value in row.items() if key not in {"registration_data", "unpacked_data"}}
               for row in rows]


if __name__ == "__main__":
    print(json.dumps(probe(sys.argv[1:])))
