import json
import subprocess

from marshal_core.review_git import review_git
from marshal_core.review_python_worker_recycle import worker_recycle_observations


PATH = "Lib/concurrent/futures/process.py"
STALE = """
class _ResultItem:
    def __init__(self, exit_pid=None):
        self.exit_pid = exit_pid

def _sendback_result(result_queue, work_id, result=None, exception=None, exit_pid=None):
    result_queue.put(_ResultItem(work_id, result=result, exception=exception, exit_pid=exit_pid))

def _process_worker(call_queue, result_queue, initializer, initargs, max_tasks=None):
    num_tasks = 0
    exit_pid = None
    while True:
        if max_tasks is not None:
            num_tasks += 1
            if num_tasks >= max_tasks:
                exit_pid = os.getpid()
        _sendback_result(result_queue, call_item.work_id, result=r, exit_pid=exit_pid)
        if exit_pid is not None:
            return

class _ExecutorManagerThread:
    def run(self):
        if result_item is not None:
            self.process_result_item(result_item)
            process_exited = result_item.exit_pid is not None
            if process_exited:
                p = self.processes.pop(result_item.exit_pid)
                p.join()
            del result_item
            if executor := self.executor_reference():
                if process_exited:
                    with self.shutdown_lock:
                        executor._adjust_process_count()
                else:
                    executor._idle_worker_semaphore.release()
                del executor

class ProcessPoolExecutor:
    def __init__(self, *, max_tasks_per_child=None):
        self._idle_worker_semaphore = threading.Semaphore(0)
        self._max_tasks_per_child = max_tasks_per_child

    def _adjust_process_count(self):
        if self._idle_worker_semaphore.acquire(blocking=False):
            return
        process_count = len(self._processes)
        if process_count < self._max_workers:
            self._spawn_process()

    def _replace_dead_worker(self):
        assert self._shutdown_lock.locked()
        if self._shutdown_thread and not self._pending_work_items:
            return
        if len(self._processes) < self._max_workers:
            self._spawn_process()

    def _spawn_process(self):
        p = self._mp_context.Process(
            target=_process_worker,
            args=(self._call_queue,self._result_queue,self._initializer,self._initargs,self._max_tasks_per_child),
        )
        p.start()
        self._processes[p.pid] = p
"""
FIXED = STALE.replace("executor._adjust_process_count()", "executor._replace_dead_worker()")


def test_worker_observation_requires_exit_retirement_and_the_idle_acquire_before_spawn():
    sources = {"base": FIXED, "head": STALE}
    line = next(i for i, text in enumerate(STALE.splitlines(), 1) if "executor._adjust_process_count()" in text)
    changed = {PATH: {line: "changed_line"}}

    def read(side, path):
        assert path == PATH
        return sources[side].splitlines(keepends=True)

    [issue] = worker_recycle_observations(changed, read)
    assert issue["line"] == line and issue["stalls"]
    assert issue["observed_spawn_run"]["live_workers"] == 0
    assert issue["observed_spawn_run"]["pending"] == 2
    assert worker_recycle_observations({PATH: {line: "context"}}, read) == []
    sources["head"] = STALE.replace("if self._idle_worker_semaphore", "if self._processes and self._idle_worker_semaphore")
    assert worker_recycle_observations(changed, read) == []
    sources["head"] = STALE.replace("num_tasks += 1", "num_tasks += 2")
    assert worker_recycle_observations(changed, read) == []
    sources.update(base=STALE, head=FIXED)
    [repair] = worker_recycle_observations(changed, read)
    assert not repair["stalls"] and repair["observed_spawn_run"]["completed"] == 6


def test_worker_observation_routes_to_dispatch_hunk_and_leaves_repair_as_data(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", tmp_path, *args], text=True).strip()

    def write(path, source):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)

    def save():
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "snapshot")
        return git("rev-parse", "HEAD")

    class Capture:
        name = "offline"

        def __init__(self):
            self.requests = []

        def complete(self, system, user, max_tokens):
            self.requests.append(json.loads(user))
            return '{"findings":[]}', {}

    git("init", "-q")
    write(PATH, FIXED)
    base = save()
    write(PATH, STALE)
    for name in ("first", "second"):
        write(f"docs/{name}.md", "p" * 2200)
    changed = save()
    model = Capture()
    report = review_git(tmp_path, base, changed, model, max_calls=3, max_input_chars=3200,
                        split_large_patch=True, check_stdlib_call_context=True)
    [unit] = report["worker_recycle_units"]
    [request] = [row for row in model.requests if "Pinned ProcessPoolExecutor trace" in row["related_source"]]
    assert PATH in request["patch"] and len(model.requests) == 3
    assert unit["observations"][0]["observed_spawn_run"]["acquire_succeeded"]

    write(PATH, FIXED)
    repaired = save()
    model = Capture()
    report = review_git(tmp_path, changed, repaired, model, max_calls=1, check_stdlib_call_context=True)
    assert report["worker_recycle_repairs"][0]["after"] == "direct_replacement"
    assert "Pinned ProcessPoolExecutor trace" not in model.requests[0]["related_source"]
