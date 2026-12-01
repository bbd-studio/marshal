import json

from marshal_core import cli


def test_advisory_control_references_require_a_pass_in_the_finding_unit(tmp_path, capsys):
    report = {
        "patch_sha256": "a" * 64,
        "findings": [
            {"key": "valid", "file": "queue.py"},
            {"key": "wrong_unit", "file": "queue.py"},
            {"key": "wrong_path", "file": "worker.py"},
            {"key": "failed_check", "file": "queue.py"},
            {"key": "duplicate_control", "file": "queue.py"},
            {"key": "preserve", "file": "queue.py"},
        ],
        "checks": {"comparisons": [
            {"id": "passing", "head": {"status": "pass"}},
            {"id": "failing", "head": {"status": "fail"}},
            {"id": "ambiguous", "head": {"status": "pass"}},
        ]},
        "verified_controls": [
            {"check_id": "passing", "paths": ["queue.py"]},
            {"check_id": "failing", "paths": ["queue.py"]},
            {"check_id": "ambiguous", "paths": ["queue.py"], "input": {"owner": "first"}},
            {"check_id": "ambiguous", "paths": ["queue.py"], "input": {"owner": "second"}},
        ],
        "observations": {"units": [{"unit": 1, "check_ids": ["passing", "failing", "ambiguous"]}, {"unit": 2}]},
        "calls": [
            {"unit": 1, "patch_location_checks": dict.fromkeys(
                ("valid", "wrong_path", "failed_check", "duplicate_control"), "changed_line",
            )},
            {"unit": 2, "patch_location_checks": {"wrong_unit": "changed_line"}},
        ],
    }
    cited = {"failed_check": "failing", "duplicate_control": "ambiguous"}
    decisions = {"findings": [
        {"key": key, "decision": "refuted", "reason": "claims this control applies",
         "check_id": cited.get(key, "passing")}
        for key in ("valid", "wrong_unit", "wrong_path", "failed_check", "duplicate_control", "absent")
    ] + [{"key": "preserve", "decision": "keep", "reason": "independent finding"}]}
    report_path, decisions_path = tmp_path / "report.json", tmp_path / "decisions.json"
    report_path.write_text(json.dumps(report))
    decisions_path.write_text(json.dumps(decisions))
    assert cli.main(["review-control-references", str(report_path), str(decisions_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["patch_sha256"] == report["patch_sha256"]
    assert [row["reference_status"] for row in result["findings"]] == [
        "reference_valid", "control_not_supplied_to_finding_unit",
        "outside_control_paths", "no_passing_control", "ambiguous_control", "unknown_finding", "kept",
    ]
    assert json.loads(report_path.read_text()) == report
