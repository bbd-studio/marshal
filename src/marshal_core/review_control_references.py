"""Check the evidence references in advisory review decisions."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ControlDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    key: str = Field(min_length=1)
    decision: Literal["keep", "refuted"]
    check_id: str | None = None
    reason: str = Field(min_length=1)


class ControlDecisions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    findings: list[ControlDecision]

    @model_validator(mode="after")
    def unique_findings(self):
        if len({decision.key for decision in self.findings}) != len(self.findings):
            raise ValueError("each finding may have only one decision")
        return self


def check_control_references(report: dict, decisions: ControlDecisions) -> dict:
    """Verify a control passed on head and was supplied to the finding's review unit."""
    findings = {row["key"]: row for row in report["findings"]}
    controls = {}
    ambiguous_controls = set()
    for row in report.get("verified_controls", []):
        check_id = row["check_id"]
        if check_id in controls and row != controls[check_id]:
            ambiguous_controls.add(check_id)
        controls[check_id] = row
    comparisons = {row["id"]: row for row in (report.get("checks") or {}).get("comparisons", [])}
    observation_units = (report.get("observations") or {}).get("units", [])
    supplied = {row["unit"]: set(row.get("check_ids", [])) for row in observation_units}
    finding_units = {}
    for call in report.get("calls", []):
        for key in call.get("patch_location_checks", {}):
            finding_units.setdefault(key, set()).add(call["unit"])

    audited = []
    for decision in decisions.findings:
        finding = findings.get(decision.key)
        control = controls.get(decision.check_id)
        comparison = comparisons.get(decision.check_id)
        if finding is None:
            status = "unknown_finding"
        elif decision.decision == "keep":
            status = "kept"
        elif control is None or comparison is None or comparison["head"]["status"] != "pass":
            status = "no_passing_control"
        elif decision.check_id in ambiguous_controls:
            status = "ambiguous_control"
        elif control["paths"] and finding["file"] not in control["paths"]:
            status = "outside_control_paths"
        elif supplied and not any(decision.check_id in supplied.get(unit, ())
                                  for unit in finding_units.get(decision.key, ())):
            status = "control_not_supplied_to_finding_unit"
        elif control["paths"] and not supplied:
            status = "unit_provenance_unavailable"
        else:
            status = "reference_valid"
        audited.append({**decision.model_dump(), "reference_status": status})
    return {"patch_sha256": report["patch_sha256"], "findings": audited}
