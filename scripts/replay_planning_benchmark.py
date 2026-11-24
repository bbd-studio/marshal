"""Replay input planning, fixture feedback and retries from recorded source outcomes."""

import argparse
import json
from hashlib import sha256
from itertools import product
from pathlib import Path

from marshal_core.review_test_inputs import continue_priority_inputs, plan_test_inputs
from marshal_core.review_value_fixtures import ValueFixtureSet, build_value_fixture_feedback

DEFAULT_FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/planning_benchmark.json"


def _key(data):
    return json.dumps(data, sort_keys=True, allow_nan=False)


def _feedback(patch, source, checks, digest):
    return build_value_fixture_feedback(patch, ValueFixtureSet.model_validate({
        "patch_sha256": source["patch_sha256"], "base_revision": source["base"],
        "head_revision": source["head"], "definition_sha256": digest, "fixtures": checks,
    }))


def _observed_checks(records, choices, *, stage):
    checks = []
    for index, chosen in enumerate(choices):
        key = _key(chosen)
        if key not in records:
            raise ValueError(f"no recorded result for {stage} input {key}")
        for item in records[key]:
            check = {**item["check"], "id": f"{stage}-{index}-{item['check']['id']}"}
            checks.append({**item, "check": check})
    return checks


def _replay_case(case, patch, digest):
    source = case["source"]
    if sha256(patch.encode()).hexdigest() != source["patch_sha256"]:
        raise ValueError(f"patch digest mismatch for {case['id']}")
    domain, targets = case["domain"], case["targets"]
    budget = case["input_limit"]
    initial_count = case["initial_inputs"]
    if type(initial_count) is not int or not 0 < initial_count < budget:
        raise ValueError("benchmark requires a nonempty prefix and a remaining budget")
    initial = plan_test_inputs(
        domain, priority_cases=targets, limit=initial_count, pack_priority_cases=True,
    )["cases"]
    records = {}
    partial = {}
    for row in case["recordings"]:
        key = _key(row["input"])
        if key in records:
            raise ValueError(f"duplicate recording for {case['id']}")
        records[key] = row["checks"]
        partial[key] = row.get("initial_checks", row["checks"])
        if any(_key(check["input"]) != key for check in records[key] + partial[key]):
            raise ValueError(f"recording input mismatch for {case['id']}")
    declared = {_key(dict(zip(domain, values, strict=True))) for values in product(*domain.values())}
    if records.keys() != declared:
        raise ValueError(f"recordings do not cover the declared domain for {case['id']}")
    prefix_checks = _observed_checks(partial, initial, stage="initial")
    feedback = _feedback(patch, source, prefix_checks, digest)
    outcomes = {}
    for arm in ("baseline", "current"):
        supplied = feedback
        if arm == "baseline" and case["baseline"] == "syntactic":
            supplied = [
                {"input": row, "verified": [
                    i for i, target in enumerate(targets)
                    if all(_key(row.get(field)) == _key(value) and field in row
                           for field, value in target.items())
                ]}
                for row in initial
            ]
        elif arm == "baseline" and case["baseline"] == "without_retries":
            supplied = [{key: value for key, value in item.items() if key != "retry"} for item in feedback]
        if arm == "baseline" and case["baseline"] == "fixed":
            planned = plan_test_inputs(
                domain, priority_cases=targets, limit=budget, pack_priority_cases=True,
            )["cases"]
            if planned[:initial_count] != initial:
                raise ValueError("fixed and adaptive plans must have the same prefix")
            followups, retries = planned[initial_count:], []
        else:
            plan = continue_priority_inputs(
                domain, priority_cases=targets, observations=supplied, limit=budget - initial_count,
            )
            followups, retries = plan["cases"], plan.get("retries", [])
        final = _feedback(
            patch, source, prefix_checks + _observed_checks(records, followups, stage="followup"), digest,
        )
        verified = sorted({index for row in final for index in row["verified"]})
        measurement = {"executions": len(initial) + len(followups), "verified": verified,
                       "retries": len(retries)}
        outcomes[arm] = {**measurement, "matches_expectation": measurement == case["expected"][arm],
                         "followups": followups}
    return {"id": case["id"], "trial": case["trial"], "source": source,
            "target_count": len(targets), "recorded_inputs": len(records), "outcomes": outcomes}


def replay(path: Path = DEFAULT_FIXTURES) -> dict:
    raw = path.read_bytes()
    dataset = json.loads(raw)
    if dataset["schema_version"] != 1:
        raise ValueError("unsupported planning benchmark schema")
    digest = sha256(raw).hexdigest()
    cases = dataset["cases"]
    if len({case["id"] for case in cases}) != len(cases):
        raise ValueError("benchmark case IDs must be distinct")
    rows = []
    for case in cases:
        if case["baseline"] not in {"fixed", "syntactic", "without_retries"}:
            raise ValueError(f"unknown baseline for {case['id']}")
        patch = dataset["patches"][case["source"]["patch_sha256"]]
        rows.append(_replay_case(case, patch, digest))
    totals = {}
    for arm in ("baseline", "current"):
        outcomes = [row["outcomes"][arm] for row in rows]
        totals[arm] = {
            "executions": sum(outcome["executions"] for outcome in outcomes),
            "verified_targets": sum(len(outcome["verified"]) for outcome in outcomes),
            "retries": sum(outcome["retries"] for outcome in outcomes),
            "unexpected_cases": [row["id"] for row in rows
                                 if not row["outcomes"][arm]["matches_expectation"]],
        }
    return {
        "fixture_sha256": digest, "case_count": len(rows),
        "target_count": sum(row["target_count"] for row in rows),
        "recorded_inputs": sum(row["recorded_inputs"] for row in rows),
        "source_artifacts_sha256": dataset["source_artifacts_sha256"],
        "totals": totals, "cases": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path, nargs="?", default=DEFAULT_FIXTURES)
    report = replay(parser.parse_args().fixtures)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return int(any(arm["unexpected_cases"] for arm in report["totals"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
