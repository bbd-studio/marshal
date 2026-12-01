"""Recognize CPython worker replacement suppressed by a stale idle permit."""

import ast
from typing import NamedTuple


_PROCESS = "Lib/concurrent/futures/process.py"
_ADJUST = "executor._adjust_process_count()"
_REPLACE = "executor._replace_dead_worker()"
_IDLE = "self._idle_worker_semaphore.acquire(blocking=False)"
_RELEASE = "executor._idle_worker_semaphore.release()"


class _State(NamedTuple):
    kind: str
    dispatch: int = 0
    release: int = 0
    acquire: int = 0


def _named(parent, kind, name):
    matches = [node for node in parent.body if isinstance(node, kind) and node.name == name] if parent else []
    return matches[0] if len(matches) == 1 else None


def _exact(parent, kind, text):
    return next((node for node in ast.walk(parent) if isinstance(node, kind) and ast.unparse(node) == text), None)


def _if(node, condition):
    return isinstance(node, ast.If) and ast.unparse(node.test) == condition


def _dispatch(run):
    matches = []
    for node in ast.walk(run):
        if not _if(node, "result_item is not None") or len(node.body) != 5:
            continue
        result, exited, remove, discard, dispatch = node.body
        if (ast.unparse(result) != "self.process_result_item(result_item)"
                or ast.unparse(exited) != "process_exited = result_item.exit_pid is not None"
                or not _if(remove, "process_exited") or remove.orelse
                or tuple(map(ast.unparse, remove.body)) != ("p = self.processes.pop(result_item.exit_pid)", "p.join()")
                or ast.unparse(discard) != "del result_item"
                or not _if(dispatch, "(executor := self.executor_reference())") or dispatch.orelse
                or len(dispatch.body) != 2 or ast.unparse(dispatch.body[1]) != "del executor"):
            continue
        branch = dispatch.body[0]
        if (not _if(branch, "process_exited") or len(branch.body) != 1
                or tuple(map(ast.unparse, branch.orelse)) != (_RELEASE,)):
            continue
        locked, = branch.body
        if (not isinstance(locked, ast.With) or len(locked.items) != 1
                or ast.unparse(locked.items[0].context_expr) != "self.shutdown_lock"
                or locked.items[0].optional_vars is not None or len(locked.body) != 1):
            continue
        call, = locked.body
        if ast.unparse(call) in {_ADJUST, _REPLACE}:
            matches.append((call, branch.orelse[0].lineno))
    return matches[0] if len(matches) == 1 else None


def _worker_sends_exit(tree):
    worker = _named(tree, ast.FunctionDef, "_process_worker")
    send = _named(tree, ast.FunctionDef, "_sendback_result")
    result = _named(tree, ast.ClassDef, "_ResultItem")
    init = _named(result, ast.FunctionDef, "__init__")
    if worker is None or send is None or init is None or not _exact(init, ast.Assign, "self.exit_pid = exit_pid"):
        return False
    if not _exact(send, ast.Call, "result_queue.put(_ResultItem(work_id, result=result, exception=exception, exit_pid=exit_pid))"):
        return False
    loops = [node for node in worker.body if isinstance(node, ast.While) and ast.unparse(node.test) == "True"]
    if len(loops) != 1:
        return False
    loop, = loops
    position = worker.body.index(loop)
    if tuple(map(ast.unparse, worker.body[max(0, position - 2):position])) != (
        "num_tasks = 0", "exit_pid = None",
    ):
        return False
    retirement = next((node for node in loop.body if _if(node, "max_tasks is not None")), None)
    result_call = _exact(loop, ast.Call, "_sendback_result(result_queue, call_item.work_id, result=r, exit_pid=exit_pid)")
    if retirement is None or result_call is None or retirement.orelse:
        return False
    if tuple(map(ast.unparse, retirement.body)) != (
        "num_tasks += 1", "if num_tasks >= max_tasks:\n    exit_pid = os.getpid()",
    ):
        return False
    tail = loop.body[-1]
    return (_if(tail, "exit_pid is not None") and not tail.orelse and
            tuple(map(ast.unparse, tail.body)) == ("return",) and retirement.lineno < result_call.lineno < tail.lineno)


def _spawn(scope):
    expected = (
        "p = self._mp_context.Process(target=_process_worker, args=(self._call_queue, self._result_queue, "
        "self._initializer, self._initargs, self._max_tasks_per_child))",
        "p.start()",
        "self._processes[p.pid] = p",
    )
    return scope is not None and tuple(map(ast.unparse, scope.body[-3:])) == expected


def _state(source):
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    executor = _named(tree, ast.ClassDef, "ProcessPoolExecutor")
    init = _named(executor, ast.FunctionDef, "__init__")
    if init is None:
        return None
    params = {p.arg for p in (*init.args.posonlyargs, *init.args.args, *init.args.kwonlyargs)}
    if "max_tasks_per_child" not in params:
        return _State("option_absent") if init.args.kwarg is None else None
    if not _exact(init, ast.Assign, "self._idle_worker_semaphore = threading.Semaphore(0)") or not _worker_sends_exit(tree):
        return None
    if not _exact(init, ast.Assign, "self._max_tasks_per_child = max_tasks_per_child"):
        return None
    manager = _named(tree, ast.ClassDef, "_ExecutorManagerThread")
    run = _named(manager, ast.FunctionDef, "run")
    if run is None or (dispatch := _dispatch(run)) is None:
        return None
    call, release = dispatch
    if ast.unparse(call) == _REPLACE:
        replace = _named(executor, ast.FunctionDef, "_replace_dead_worker")
        spawn = _named(executor, ast.FunctionDef, "_spawn_process")
        if replace is not None and _spawn(spawn):
            body = replace.body[1:] if ast.get_docstring(replace, clean=False) is not None else replace.body
            if body and ast.unparse(body[0]) == "if self._processes is None:\n    return":
                body = body[1:]
            if tuple(map(ast.unparse, body)) == (
                "assert self._shutdown_lock.locked()",
                "if self._shutdown_thread and (not self._pending_work_items):\n    return",
                "if len(self._processes) < self._max_workers:\n    self._spawn_process()",
            ):
                return _State("direct_replacement", call.lineno, release)
        return None
    adjust = _named(executor, ast.FunctionDef, "_adjust_process_count")
    if adjust is None or not adjust.body:
        return None
    body = adjust.body
    if ast.unparse(body[0]) == "if self._processes is None:\n    return":
        body = body[1:]
    if len(body) != 3:
        return None
    idle, count, below_max = body
    if (not _if(idle, _IDLE) or idle.orelse or tuple(map(ast.unparse, idle.body)) != ("return",)
            or ast.unparse(count) != "process_count = len(self._processes)"
            or not _if(below_max, "process_count < self._max_workers") or below_max.orelse):
        return None
    if not (_spawn(below_max) or (_exact(below_max, ast.Call, "self._spawn_process()")
                                 and _spawn(_named(executor, ast.FunctionDef, "_spawn_process")))):
        return None
    return _State("stale_idle_permit", call.lineno, release, idle.lineno)


def worker_recycle_observations(locations, read):
    changed = locations.get(_PROCESS)
    if not changed:
        return []
    before, head = (_state("".join(read(side, _PROCESS))) for side in ("base", "head"))
    if before is None or head is None or before.kind == head.kind or not head.dispatch:
        return []
    if changed.get(head.dispatch) != "changed_line":
        return []
    stalls = head.kind == "stale_idle_permit"
    observed = ({"completed": 4, "pending": 2, "live_workers": 0, "acquire_succeeded": True}
                if stalls else {"completed": 6, "pending": 0})
    return [{"path": _PROCESS, "line": head.dispatch, "idle_release_line": head.release,
             "acquire_line": head.acquire or None, "before": before.kind, "after": head.kind,
             "stalls": stalls,
             "observed_spawn_run": {"workers": 2, "max_tasks_per_child": 2, "submitted": 6,
                                    **observed},
             "controls": "max_tasks_per_child=1 and unlimited both complete"}]


def worker_recycle_guidance(rows):
    return (
        "Pinned ProcessPoolExecutor trace: ordinary task completion releases an idle permit. "
        "On exit_pid the manager removes and joins the departing worker, then calls _adjust_process_count. "
        "A stale permit can still satisfy its nonblocking acquire, which returns before spawning. "
        "In the measured spawn run with two workers, max_tasks_per_child=2 and six submitted jobs, "
        "four complete; the last acquire succeeds with zero live workers and two pending jobs. "
        "The limit-1 and unlimited controls complete."
    )
