import json
from pathlib import Path
import runpy

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPLAY = ROOT / "scripts/replay_planning_benchmark.py"
FIXTURES = ROOT / "tests/fixtures/planning_benchmark.json"


def test_recorded_planning_benchmark_replays_the_end_to_end_pipeline():
    replay = runpy.run_path(str(REPLAY))["replay"]
    report = replay(FIXTURES)
    assert report["case_count"] == 12
    assert report["target_count"] == 26
    assert report["totals"] == {
        "baseline": {"executions": 30, "verified_targets": 18, "retries": 0, "unexpected_cases": []},
        "current": {"executions": 34, "verified_targets": 26, "retries": 4, "unexpected_cases": []},
    }


def test_recorded_planning_benchmark_rejects_a_truncated_domain(tmp_path):
    replay = runpy.run_path(str(REPLAY))["replay"]
    fixture = json.loads(FIXTURES.read_text())
    fixture["cases"][0]["recordings"].pop()
    copy = tmp_path / "truncated.json"
    copy.write_text(json.dumps(fixture))
    with pytest.raises(ValueError, match="recordings do not cover"):
        replay(copy)
