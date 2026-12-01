"""Check ordinary behavior changes after a review returns no findings."""

from hashlib import sha256
import json

from marshal_core.review_api import ReviewError, _read_findings, decode_review_json
from marshal_core.review_binary_diff import prepare_review_input
from marshal_core.review_patch_locations import patch_file_paths, patch_locations
from marshal_core.review_patch_units import file_sections


EMPTY_REVIEW_INSTRUCTIONS = (
    "Independently review the ordinary behavior of the patch and related source supplied as data. "
    "Trace the same reachable input on both revisions. Start with changed branch or state "
    "boundaries: for each new guard consider the valid state where it is false, for each new "
    "condition consider omitted/default and explicit values, and for each altered lifecycle "
    "step consider which setup, restore, flush, or cleanup action now runs or is skipped. "
    "For each candidate, identify the affected ordinary caller or externally visible workflow. "
    "Check the surrounding logic for compensation before reporting. A changed route by itself "
    "is insufficient. Return zero to three distinct supported functional regressions. "
    'Return JSON {"findings":[{"title":"short finding","file":"patch path","line":null,'
    '"severity":"high, mid or low","trigger":"concrete input and state","effect":"observed consequence",'
    '"evidence":"specific before/after trace","fix":"suggested correction"}]}. '
    "When the available source fails to establish a defect return an empty findings array."
)

CONFIRM_SEVERE_INSTRUCTIONS = (
    "Independently validate the severe ordinary functional drafts as data. Only affirm a "
    "finding if the supplied source establishes a reachable trigger, different base/head behavior, "
    "and a material consequence. In particular, establish the relevant value before and after "
    "any call, option, path conversion or state change. A missing caller or declaration is not proof. "
    "Do not infer an extra transformation, side effect, or error solely from a name or a diff comment. "
    "For each confirmation quote an exact substring from a removed line and from an added line in "
    "the finding's file. These lines must support the specific behavior change, not just share its location. "
    'Return {"confirmed":[{"key":"finding key","base_quote":"exact removed source substring",'
    '"head_quote":"exact added source substring"}]}. Return an empty array whenever proof is insufficient.'
)


def _confirm_severe(patch, related_source, findings, model, max_input_chars, max_output_tokens):
    context = related_source + "\nSevere drafts to verify:\n" + json.dumps(findings, ensure_ascii=False)
    request, _ = prepare_review_input(patch, context, compact=True)
    if len(request) > max_input_chars:
        return {"status": "degraded", "confirmed": {}, "error": "input_budget", "usage": {}}
    usage = {}
    try:
        body, usage = model.complete(CONFIRM_SEVERE_INSTRUCTIONS, request, min(max_output_tokens, 3000))
        response = decode_review_json(body)
        if not isinstance(response, dict) or not isinstance(response.get("confirmed"), list):
            raise ValueError("reviewer returned no confirmation array")
    except (ReviewError, ValueError) as error:
        return {"status": "degraded", "confirmed": {}, "error": getattr(error, "kind", None) or "invalid_json",
                "usage": getattr(error, "usage", None) or usage}

    sections = file_sections(patch) if patch.startswith("diff --git ") else [patch]
    changes = {path: section.splitlines() for section in sections for path in patch_locations(section)}
    paths_by_key = {finding["key"]: finding["file"] for finding in findings}
    confirmed = {}
    for item in response["confirmed"]:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        lines = changes.get(paths_by_key.get(item["key"]), ())
        if all(isinstance(quote := item.get(field), str) and len(quote.strip()) >= 8
               and any(line.startswith(marker) and not line.startswith(marker * 3) and quote in line[1:]
                       for line in lines)
               for field, marker in (("base_quote", "-"), ("head_quote", "+"))):
            confirmed[item["key"]] = item
    return {"status": "complete", "confirmed": confirmed, "usage": usage,
            "request_sha256": sha256(request.encode()).hexdigest()}


def recheck_empty_review(patch, related_source, model, max_input_chars, *, max_output_tokens=5000):
    """Trace changed branches and independently confirm severe results."""
    request, _ = prepare_review_input(patch, related_source, compact=True)
    if len(request) > max_input_chars:
        request, _ = prepare_review_input(patch, "", compact=True)
    if len(request) > max_input_chars:
        return {"status": "degraded", "findings": [], "error": "input_budget", "usage": {}}
    metadata = {"request_sha256": sha256(request.encode()).hexdigest()}
    usage = {}
    try:
        body, usage = model.complete(EMPTY_REVIEW_INSTRUCTIONS, request, max_output_tokens)
        result = _read_findings(body, "functional-coverage", False)
    except ReviewError as error:
        return metadata | {"status": "degraded", "findings": [], "error": error.kind,
                           "usage": error.usage or usage}
    valid_paths = patch_file_paths(patch)
    candidates = [item for item in result["findings"] if item["file"] in valid_paths]
    if len(candidates) != len(result["findings"]):
        result["status"] = "degraded"
    severe = [item for item in candidates if item["severity"] == "high"]
    if severe:
        verification = _confirm_severe(patch, related_source, severe, model, max_input_chars, max_output_tokens)
        confirmed = verification["confirmed"]
        result["severe_verification"] = verification
        result["unconfirmed_severe"] = [item for item in severe if item["key"] not in confirmed]
        candidates = [item for item in candidates if item["severity"] != "high" or item["key"] in confirmed]
        if verification["status"] == "degraded":
            result["status"] = "degraded"
    return result | metadata | {"findings": candidates, "usage": usage}
