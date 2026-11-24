from pathlib import Path
import runpy


ROOT = Path(__file__).resolve().parents[1]


def test_recorded_functional_benchmark_replays_with_the_current_check_engine():
    replay = runpy.run_path(str(ROOT / "scripts/replay_functional_benchmark.py"))["replay"]
    report = replay(ROOT / "tests/fixtures/functional_benchmark.json")
    current, baseline = (report["totals"][arm] for arm in ("current", "baseline"))

    assert all(row["outcomes"]["current"]["correct"] for row in report["cases"])
    assert current["historical_replays_hit"] == 34
    assert len(current["historical_issues_hit_in_every_repetition"]) == 17
    assert current["normal_control_alerts"] == current["missed_local_faults"] == []
    assert baseline["historical_replays_hit"] == 8
    assert baseline["missed_historical_replays"]
