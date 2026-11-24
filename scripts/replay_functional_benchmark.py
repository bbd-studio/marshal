"""Replay recorded functional observations on an installed Marshal."""

import argparse
import json
from collections import defaultdict
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from marshal_core.review_checks import compare_checks
from marshal_core.review_values import (
    ExceptionCheck,
    NumericRelationCheck,
    ValueCheck,
    value_check_evidence,
)

DEFAULT_FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/functional_benchmark.json"
CHECK = TypeAdapter(ValueCheck | ExceptionCheck | NumericRelationCheck)
REPLAY_PATCH = """diff --git a/replay.txt b/replay.txt
--- a/replay.txt
+++ b/replay.txt
@@ -1 +1 @@
-base observation
+head observation
"""


def _check(case, arm, digest):
    options = dict(case["policies"][arm])
    base, head = case["observations"]
    if options.pop("raised_as_unavailable", False):
        base, head = (
            {"status": "error", "evidence": "Application exception recorded as unavailable."}
            if value["status"] == "raised"
            else value
            for value in (base, head)
        )
    rule = CHECK.validate_python(
        {"id": case["id"], "title": case["issue"], "base": base, "head": head, **options}
    )
    evidence = value_check_evidence(
        REPLAY_PATCH,
        [rule],
        base_revision=case["source"]["base"],
        head_revision=case["source"]["head"],
        definition_sha256=digest,
    )
    (result,) = compare_checks(evidence.checks)["comparisons"]
    return [result["base"]["status"], result["head"]["status"]], result["status"]


def replay(path: Path = DEFAULT_FIXTURES) -> dict:
    raw = path.read_bytes()
    dataset = json.loads(raw)
    if dataset["schema_version"] != 1:
        raise ValueError("unsupported functional benchmark schema")
    digest = sha256(raw).hexdigest()
    arms = ("baseline", "current")
    cases = dataset["cases"]
    if len({case["id"] for case in cases}) != len(cases):
        raise ValueError("benchmark case IDs must be distinct")

    rows = []
    for case in cases:
        outcomes = {}
        for arm in arms:
            states, classification = _check(case, arm, digest)
            outcomes[arm] = {
                "states": states,
                "classification": classification,
                "correct": states == case["expected_states"],
            }
        rows.append(
            {
                key: case[key]
                for key in ("id", "issue", "trial", "role", "source", "expected_states")
            }
            | {"outcomes": outcomes}
        )

    report = {}
    for arm in arms:
        matches = defaultdict(set)
        required = defaultdict(set)
        incorrect = defaultdict(list)
        for row in rows:
            if row["role"] == "history":
                source = row["source"]
                issue = f"{source['repository']}#{source['pr']}:{row['issue']}"
                required[issue].add(row["trial"])
                if row["outcomes"][arm]["correct"]:
                    matches[issue].add(row["trial"])
            if not row["outcomes"][arm]["correct"]:
                incorrect[row["role"]].append(row["id"])
        report[arm] = {
            "historical_replays_hit": sum(map(len, matches.values())),
            "distinct_historical_issues_hit": sorted(matches),
            "historical_issues_hit_in_every_repetition": sorted(
                issue for issue, trials in required.items() if trials == matches.get(issue)
            ),
            "missed_historical_replays": incorrect["history"],
            "normal_control_alerts": incorrect["normal"],
            "missed_local_faults": incorrect["local_fault"],
        }

    return {
        "fixture_sha256": digest,
        "case_count": len(cases),
        "source_artifacts_sha256": dataset["source_artifacts_sha256"],
        "totals": report,
        "cases": rows,
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("fixtures", type=Path, nargs="?", default=DEFAULT_FIXTURES)
    report = replay(cli.parse_args().fixtures)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if any(not row["outcomes"]["current"]["correct"] for row in report["cases"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
