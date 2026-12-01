"""Marshal 薄 CLI — skill 的确定性执行器。JSON 出入,错误非零退出。

db 路径解析为绝对 $MARSHAL_HOME/marshal.db,与 cwd 无关。
"""
import argparse
from contextlib import contextmanager
import json
import os
import re
import subprocess
import sys
import tomllib
import uuid
from pathlib import Path

import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from marshal_core.config import db_url as _db_url, marshal_home as _marshal_home
from marshal_core.knowledge.models import ensure_schema
from marshal_core.knowledge.store import Store
from marshal_core.onboard.estimate import estimate_cost
from marshal_core.onboard.detect import detect_repo
from marshal_core.onboard.report import tech_debt_signals
from marshal_core.plangate.service import plan_review, isolated_store
from marshal_core.review import (
    aggregate_review, assign_refute_lenses, ratchet_lenses, verify_findings,
)
from marshal_pack_cowboy.pack import CowboyPack

_PACK = CowboyPack()

_SKILL_HOSTS = {
    "claude": (Path(".claude/skills"), Path(".claude/skills")),
    "codex": (Path(".agents/skills"), Path(".agents/skills")),
}
_SKILLS_BY_HOST = {
    "claude": ("marshal", "onboard", "plan-cost"),
    "codex": ("marshal", "onboard", "plan-cost", "marshal-pr-sweep"),
}


def _symlink_points_to(link: Path, target: Path) -> bool:
    """Whether link is a symlink already managed by this Marshal checkout."""
    if not link.is_symlink():
        return False
    try:
        return link.resolve(strict=False) == target.resolve(strict=False)
    except (OSError, RuntimeError):
        return False


def _marshal_checkout_for_skill_link(link: Path, host: str, name: str) -> Path | None:
    """Return the checkout root for a live link to the same bundled Marshal skill."""
    if not link.is_symlink():
        return None
    try:
        target = link.resolve(strict=True)
        checkout = target.parents[2]
    except (IndexError, OSError, RuntimeError):
        return None
    source_root, _ = _SKILL_HOSTS[host]
    if target != (checkout / source_root / name).resolve(strict=False):
        return None
    pyproject = checkout / "pyproject.toml"
    skill_file = target / "SKILL.md"
    if not pyproject.is_file() or not skill_file.is_file():
        return None
    if not (checkout / "src" / "marshal_core" / "cli.py").is_file():
        return None
    try:
        with pyproject.open("rb") as f:
            project = tomllib.load(f)
        skill_text = skill_file.read_text(encoding="utf-8")
        _, frontmatter, _ = skill_text.split("---", 2)
        metadata = yaml.safe_load(frontmatter)
    except (OSError, ValueError, yaml.YAMLError):
        return None
    project_metadata = project.get("project")
    if not isinstance(project_metadata, dict) or project_metadata.get("name") != "marshal":
        return None
    if not isinstance(metadata, dict) or metadata.get("name") != name:
        return None
    return checkout


@contextmanager
def _setup_lock(user_home: Path):
    """Serialize setup runs on POSIX and Windows."""
    user_home.mkdir(parents=True, exist_ok=True)
    lock_path = user_home / ".marshal-setup.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        if os.name == "nt":
            import msvcrt
            import time

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write("\0")
                lock_file.flush()
            while True:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _replace_skill_link(link: Path, source: Path) -> None:
    """Atomically replace a recognized old Marshal link with the current source."""
    temp = link.with_name(f".{link.name}.marshal-{uuid.uuid4().hex}")
    try:
        temp.symlink_to(source, target_is_directory=True)
        os.replace(temp, link)
    finally:
        temp.unlink(missing_ok=True)


def _session():
    engine = create_engine(_db_url())
    ensure_schema(engine)
    return sessionmaker(bind=engine)()


def _emit(obj) -> int:
    print(json.dumps(obj, ensure_ascii=False))
    return 0


def _fail(msg: str) -> int:
    print(json.dumps({"error": msg}, ensure_ascii=False))
    return 1


def cmd_classify(a) -> int:
    scope = {"repo": a.repo, "diff_paths": a.paths, "diff_text": a.diff_text or "",
             "labels": a.labels or []}
    # Whole-file content for .github/workflows/** so the CI threat model can reason over
    # constructs outside the 3-line diff window (P2). --workflow-file path=FILE repeated.
    wf = {}
    for spec in (a.workflow_files or []):
        if "=" not in spec:
            return _fail(f"--workflow-file expects path=localfile, got: {spec}")
        rel, local = spec.split("=", 1)
        try:
            wf[rel] = Path(local).read_text(encoding="utf-8")
        except OSError as e:
            return _fail(f"cannot read workflow file {local}: {e}")
    if wf:
        scope["workflow_files"] = wf
    return _emit(_PACK.classify_detailed(scope))


def cmd_ci_scan(a) -> int:
    """P0: deterministic CI-security backstop via zizmor (GitHub Actions auditor).

    Runs `zizmor --format json` over the given workflow files and normalizes findings.
    If zizmor is absent/errors, emits a degraded record (non-zero) so the gate records
    degraded → escalate rather than a false pass (降级不谎报)."""
    import subprocess

    binary = _resolve_zizmor(a.zizmor_bin)
    if binary is None:
        print(json.dumps({"error": "zizmor not installed", "degraded": True,
                          "tool": a.zizmor_bin or "zizmor",
                          "hint": "install zizmor into the marshal venv: "
                                  "`<venv>/bin/pip install zizmor` (or pipx/uv/cargo); "
                                  "then ci-scan finds it automatically"},
                         ensure_ascii=False))
        return 1
    if not a.paths:
        return _fail("ci-scan needs --paths <workflow files>")
    try:
        proc = subprocess.run([binary, "--format", "json", *a.paths],
                              capture_output=True, text=True, timeout=a.timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(json.dumps({"error": f"zizmor invocation failed: {e}", "degraded": True},
                         ensure_ascii=False))
        return 1
    findings = _normalize_zizmor(proc.stdout)
    if findings is None:
        print(json.dumps({"error": "could not parse zizmor output", "degraded": True,
                          "raw_stderr": proc.stderr[:2000]}, ensure_ascii=False))
        return 1
    sev_rank = {"high": 3, "medium": 2, "low": 1, "informational": 0, "unknown": 0}
    by_sev = {}
    for f in findings:
        by_sev[f["severity"]] = by_sev.get(f["severity"], 0) + 1
    worst = max((sev_rank.get(f["severity"], 0) for f in findings), default=0)
    return _emit({"tool": "zizmor", "scanned": a.paths, "count": len(findings),
                  "by_severity": by_sev,
                  "worst_severity": next((s for s, r in sev_rank.items() if r == worst),
                                         "none") if findings else "none",
                  "findings": findings})


def _resolve_zizmor(explicit):
    """Find the zizmor binary. Explicit path wins; otherwise prefer the one installed
    next to the running interpreter (the marshal venv's bin, where `pip install zizmor`
    puts it) so the gate works without PATH fiddling, then fall back to PATH."""
    import shutil

    if explicit:
        return explicit if (Path(explicit).exists() or shutil.which(explicit)) else None
    venv_bin = Path(sys.executable).parent / "zizmor"
    if venv_bin.exists():
        return str(venv_bin)
    return shutil.which("zizmor")


def _normalize_zizmor(stdout: str):
    """zizmor JSON (array of findings) → [{id, severity, path, location, message}].
    Returns None on parse failure. Matches the zizmor 1.x schema: severity under
    `.determinations.severity`; path under `.locations[0].symbolic.key.{Local|Remote}`;
    line under `.locations[0].concrete.location.start_point.row`. Falls back gracefully."""
    try:
        data = json.loads(stdout or "[]")
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        data = data.get("findings") or data.get("results") or []
    if not isinstance(data, list):
        return None
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        sev = (item.get("determinations") or {}).get("severity") \
            or item.get("severity") or item.get("level") or "unknown"
        path, location = "", ""
        locs = item.get("locations") or []
        if locs and isinstance(locs[0], dict):
            sym = locs[0].get("symbolic") or {}
            key = sym.get("key") or {}
            if isinstance(key, dict):
                loc = key.get("Local") or key.get("Remote") or {}
                path = loc.get("given_path") or loc.get("path") or ""
            conc = (locs[0].get("concrete") or {}).get("location") or {}
            row = (conc.get("start_point") or {}).get("row")
            if row is not None:
                location = f"line {row}"
        out.append({"id": item.get("ident") or item.get("rule") or item.get("id") or "?",
                    "severity": str(sev).lower(),
                    "path": path or item.get("path", ""),
                    "location": location,
                    "message": item.get("desc") or item.get("message") or item.get("title", "")})
    return out


def cmd_review_quorum(a) -> int:
    # ③ 把多视角 review 发现聚合成 quorum 结论 (去重/计票/高危升 escalate)。
    return _emit(aggregate_review(json.loads(a.findings_json), quorum=a.quorum,
                                  proximity=a.proximity))


def cmd_review_api(a) -> int:
    from marshal_core.review_api import LENSES, ChatCompletionsModel, ReviewEvidenceBundle, ReviewObservations, review_patch
    from marshal_core.review_checks import CheckEvidence

    if a.explain_measured_regressions and not a.evidence_bundle:
        return _fail("--explain-measured-regressions requires --evidence-bundle")

    name = a.model or os.environ.get("MARSHAL_MODEL")
    base_url = a.base_url or os.environ.get("MARSHAL_API_BASE_URL")
    key = os.environ.get("MARSHAL_API_KEY")
    if not (name and base_url and key):
        return _fail("set MARSHAL_API_KEY and supply a model and API base URL")
    patch = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text(encoding="utf-8")
    context = Path(a.context).read_text(encoding="utf-8") if a.context else ""
    reports = [CheckEvidence.model_validate_json(Path(path).read_bytes()) for path in a.checks or ()]
    observations = (
        ReviewObservations.model_validate_json(Path(a.observations).read_bytes())
        if a.observations else None
    )
    if a.value_fixtures:
        from marshal_core.review_value_fixtures import ValueFixtureSet, build_value_fixture_evidence

        fixtures = ValueFixtureSet.model_validate_json(Path(a.value_fixtures).read_bytes())
        fixture_checks, observations = build_value_fixture_evidence(patch, fixtures)
        reports.append(fixture_checks)
    checks = reports[0] if len(reports) == 1 else reports or None
    evidence = ReviewEvidenceBundle.model_validate_json(Path(a.evidence_bundle).read_bytes()) if a.evidence_bundle else None
    model = ChatCompletionsModel(name, base_url, key, disable_thinking=a.disable_thinking,
                                 reasoning_effort=a.reasoning_effort, review_timeout=a.review_timeout)
    result = review_patch(
        patch, model,
        context=context, lenses=tuple(a.lens or LENSES), max_input_chars=a.max_input_chars,
        max_output_tokens=a.max_output_tokens, scope=a.scope, max_calls=a.max_calls, checks=checks,
        trace_edge_cases=a.trace_edge_cases, observations=observations,
        evidence=evidence, prioritize_impact=a.prioritize_impact,
    )
    if a.explain_measured_regressions:
        from marshal_core.review_measured_regressions import review_measured_regressions

        measured = review_measured_regressions(
            patch, model, evidence, max_input_chars=a.max_input_chars, max_output_tokens=a.max_output_tokens,
        )
        by_key = {finding["key"]: finding for finding in result["findings"]}
        for finding in measured["findings"]:
            if (existing := by_key.get(finding["key"])) is not None:
                existing["measured_evidence"] = finding["measured_evidence"]
            else:
                result["findings"].append(finding)
        if a.prioritize_impact:
            rank = {"high": 0, "mid": 1, "low": 2}
            result["findings"].sort(key=lambda finding: rank[finding["severity"]])
        result["aggregation"] = aggregate_review(result["findings"])
        result["measured_regression_review"] = measured
        if measured["status"] == "degraded":
            result["status"] = "degraded"
    if a.recheck_empty and not result["findings"]:
        from marshal_core.review_empty import recheck_empty_review

        recheck = recheck_empty_review(
            patch, context, model, a.max_input_chars, max_output_tokens=a.max_output_tokens,
        )
        result["findings"] = recheck["findings"]
        result["aggregation"] = aggregate_review(result["findings"])
        result["empty_review_recheck"] = recheck
        if recheck["status"] == "degraded":
            result["status"] = "degraded"
    if model.retry_events:
        result["provider_retries"] = model.retry_events
    _emit(result)
    return 0 if result["status"] == "complete" else 2


def cmd_review_control_references(a) -> int:
    from marshal_core.review_control_references import ControlDecisions, check_control_references

    report = json.loads(Path(a.report).read_bytes())
    decisions = ControlDecisions.model_validate_json(Path(a.decisions).read_bytes())
    return _emit(check_control_references(report, decisions))


def cmd_review_package_entry(a) -> int:
    from marshal_core.review_package_artifact import check_package_entry

    report = json.loads(Path(a.report).read_bytes())
    return _emit(check_package_entry(report, Path(a.archive)))


def cmd_review_package_constructor(a) -> int:
    from marshal_core.review_package_constructor import check_package_constructor

    return _emit(check_package_constructor(Path(a.source), Path(a.archive), a.integrity))


def cmd_review_evidence(a) -> int:
    from marshal_core.review_evidence import ReviewEvidenceManifest, prepare_review_evidence
    from marshal_core.review_value_fixtures import ValueFixtureSet

    patch = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text(encoding="utf-8")
    path = Path(a.manifest)
    manifest = ReviewEvidenceManifest.model_validate_json(path.read_bytes())
    fixtures = ValueFixtureSet.model_validate_json(Path(a.value_fixtures).read_bytes()) if a.value_fixtures else None
    return _emit(prepare_review_evidence(patch, manifest, fixtures=fixtures, directory=path.parent).model_dump())


def cmd_review_git(a) -> int:
    from marshal_core.review_api import ChatCompletionsModel
    from marshal_core.review_git import review_git
    from marshal_core.review_value_fixtures import ValueFixtureSet

    name = a.model or os.environ.get("MARSHAL_MODEL")
    base_url = a.base_url or os.environ.get("MARSHAL_API_BASE_URL")
    key = os.environ.get("MARSHAL_API_KEY")
    if not (name and base_url and key):
        return _fail("set MARSHAL_API_KEY and supply a model and API base URL")
    dependencies = {}
    for entry in a.dependency_source:
        package, separator, checkout = entry.partition("=")
        if not (separator and package and checkout) or package in dependencies:
            return _fail("dependency sources must be distinct PACKAGE=CHECKOUT pairs")
        dependencies[package] = Path(checkout)
    fallback = None
    if a.fallback_model or a.fallback_base_url or a.fallback_reasoning_effort:
        fallback_key = os.environ.get("MARSHAL_FALLBACK_API_KEY")
        if not (a.fallback_model and a.fallback_base_url and fallback_key):
            return _fail("supply --fallback-model, --fallback-base-url and MARSHAL_FALLBACK_API_KEY together")
        fallback = ChatCompletionsModel(a.fallback_model, a.fallback_base_url, fallback_key,
                                        disable_thinking=a.disable_thinking,
                                        reasoning_effort=a.fallback_reasoning_effort)
    model = ChatCompletionsModel(name, base_url, key, disable_thinking=a.disable_thinking,
                                 review_timeout=a.review_timeout, fallback=fallback)
    fixtures = ValueFixtureSet.model_validate_json(Path(a.value_fixtures).read_bytes()) if a.value_fixtures else None
    result = review_git(
        Path(a.checkout), a.base, a.head, model,
        max_calls=a.max_calls, max_input_chars=a.max_input_chars, max_output_tokens=a.max_output_tokens,
        dependency_sources=dependencies, check_native_contracts=a.check_native_contracts,
        check_finding_examples=a.check_finding_examples,
        check_stdlib=a.check_stdlib, check_stdlib_call_context=a.check_stdlib_call_context,
        check_css_contracts=a.check_css_contracts,
        compact_binary_headers=a.compact_binary_headers,
        stdlib_interpreters=tuple(a.stdlib_python),
        split_large_patch=a.split_large_patch,
        include_split_change_inventory=a.split_change_inventory,
        value_fixtures=fixtures,
        scenario_pass=a.scenario_pass,
        check_python_exception_flow=a.check_python_exception_flow,
        npm_constructor_archives=tuple(a.npm_constructor_archive),
        typeorm_archives=tuple(a.typeorm_archive),
        function_source=a.function_source,
        trace_workflows=a.trace_workflows,
        check_async_state=a.check_async_state,
        check_js_source_contracts=a.check_js_source_contracts,
    )
    if model.retry_events:
        result["provider_retries"] = model.retry_events
    _emit(result)
    return 0 if result["status"] == "complete" else 2


def cmd_checks_junit(a) -> int:
    from pydantic import TypeAdapter
    from marshal_core.review_checks import JUnitBaseNotApplicable, junit_check_evidence, junit_review_evidence

    if (a.test_checkout is None) != (a.test_side is None) or (a.test_checkout and not a.evidence_bundle):
        return _fail("--test-checkout and --test-side must be used together with --evidence-bundle")
    diff = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text(encoding="utf-8")
    base_not_applicable = ()
    if a.base_not_applicable:
        base_not_applicable = TypeAdapter(list[JUnitBaseNotApplicable]).validate_json(
            Path(a.base_not_applicable).read_bytes(),
        )
    evidence = junit_check_evidence(
        diff, Path(a.base_report).read_bytes(), Path(a.head_report).read_bytes(),
        base_revision=a.base_revision, head_revision=a.head_revision,
        definition_sha256=a.definition_sha256, base_not_applicable=base_not_applicable,
    )
    if a.evidence_bundle:
        bundle = junit_review_evidence(evidence, a.evidence_bundle)
        if a.test_checkout:
            from marshal_core.review_junit_sources import attach_junit_test_sources

            bundle = attach_junit_test_sources(bundle, a.test_checkout, a.test_side)
        return _emit(bundle.model_dump())
    return _emit(evidence.model_dump())


def cmd_checks_value_trials(a) -> int:
    from pydantic import TypeAdapter

    from marshal_core.review_value_trials import TrialValueRun, merge_value_trial_runs

    diff = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text(encoding="utf-8")
    adapter = TypeAdapter(list[TrialValueRun])
    base = adapter.validate_json(Path(a.base_reports).read_bytes())
    head = adapter.validate_json(Path(a.head_reports).read_bytes())
    return _emit(merge_value_trial_runs(
        diff, base, head, min_confirmations=a.min_confirmations
    ).model_dump())


def cmd_checks_repeat(a) -> int:
    from marshal_core.review_check_repeats import RecordedConditions, merge_check_repetitions
    from marshal_core.review_checks import CheckEvidence

    diff = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text(encoding="utf-8")
    paths = [Path(name).resolve() for name in a.reports]
    if len(set(paths)) != len(paths):
        raise ValueError("each check report path must be distinct")
    reports = [CheckEvidence.model_validate_json(path.read_bytes()) for path in paths]
    conditions = json.loads(Path(a.conditions).read_text(encoding="utf-8")) if a.conditions else None
    recorded = RecordedConditions.model_validate_json(
        Path(a.recorded_conditions).read_bytes()
    ) if a.recorded_conditions else None
    return _emit(merge_check_repetitions(
        diff, reports, min_confirmations=a.min_confirmations, conditions=conditions,
        recorded_conditions=recorded,
    ).model_dump())


def cmd_python_boundaries(a) -> int:
    from marshal_core.review_python_boundaries import (
        python_falsy_inputs, python_mapping_null_inputs, python_null_inputs, python_numeric_boundaries, python_numeric_comparison_pairs,
        python_string_inputs,
    )

    source = sys.stdin.read() if a.source == "-" else Path(a.source).read_text(encoding="utf-8")
    fields = json.loads(Path(a.fields).read_text(encoding="utf-8"))
    if a.call_signatures and not a.call_argument_inputs:
        raise ValueError("--call-signatures requires --call-argument-inputs")
    if (a.guard_inputs or a.guard_path_inputs or a.changed_branch_inputs or a.new_guard_pairs
            or a.assignment_inputs or a.call_argument_inputs or a.mapping_access_inputs or a.return_inputs):
        from marshal_core.review_python_guards import (
            python_assignment_inputs, python_call_argument_inputs, python_changed_branch_inputs, python_guard_inputs,
            python_guard_path_inputs, python_mapping_access_inputs, python_new_guard_pairs, python_return_inputs,
        )

        if not a.input_domain:
            raise ValueError("differential input discovery requires --input-domain")
        base_path = (a.guard_inputs or a.guard_path_inputs or a.changed_branch_inputs
                     or a.new_guard_pairs or a.assignment_inputs or a.call_argument_inputs
                     or a.mapping_access_inputs or a.return_inputs)
        base = Path(base_path).read_text(encoding="utf-8")
        domain = json.loads(Path(a.input_domain).read_text(encoding="utf-8"))
        discover = (
            python_guard_inputs if a.guard_inputs else
            python_guard_path_inputs if a.guard_path_inputs else
            python_changed_branch_inputs if a.changed_branch_inputs else
            python_new_guard_pairs if a.new_guard_pairs else
            python_mapping_access_inputs if a.mapping_access_inputs else
            python_return_inputs if a.return_inputs else
            python_call_argument_inputs if a.call_argument_inputs else python_assignment_inputs
        )
        if a.call_signatures:
            signatures = json.loads(Path(a.call_signatures).read_text(encoding="utf-8"))
            return _emit(python_call_argument_inputs(base, source, a.function, fields, domain,
                                                    signatures=signatures))
        return _emit(discover(base, source, a.function, fields, domain))
    if a.falsy_inputs:
        if not a.input_domain:
            raise ValueError("--falsy-inputs requires --input-domain")
        domain = json.loads(Path(a.input_domain).read_text(encoding="utf-8"))
        return _emit(python_falsy_inputs(source, a.function, fields, domain))
    if a.input_domain:
        raise ValueError("--input-domain requires guard, assignment, or falsy input planning")
    discover = python_numeric_boundaries
    if a.comparison_pairs:
        discover = python_numeric_comparison_pairs
    elif a.extrema_comparison_pairs:
        return _emit(python_numeric_comparison_pairs(
            source, a.function, fields, include_extrema=True,
        ))
    elif a.null_inputs:
        discover = python_null_inputs
    elif a.mapping_null_inputs:
        discover = python_mapping_null_inputs
    elif a.string_inputs:
        discover = python_string_inputs
    return _emit(discover(source, a.function, fields))


def cmd_plan_test_inputs(a) -> int:
    from marshal_core.review_test_inputs import plan_test_inputs

    source = sys.stdin.read() if a.domain == "-" else Path(a.domain).read_text(encoding="utf-8")
    isolation = json.loads(Path(a.isolate_values).read_text(encoding="utf-8")) if a.isolate_values else None
    boundaries = json.loads(Path(a.numeric_boundaries).read_text(encoding="utf-8")) if a.numeric_boundaries else None
    integer_ranges = json.loads(Path(a.integer_boundary_ranges).read_text(encoding="utf-8")) if a.integer_boundary_ranges else None
    exclusions = json.loads(Path(a.exclude).read_text(encoding="utf-8")) if a.exclude else ()
    priority_cases = json.loads(Path(a.priority_cases).read_text(encoding="utf-8")) if a.priority_cases else ()
    priorities = json.loads(Path(a.priority_groups).read_text(encoding="utf-8")) if a.priority_groups else ()
    comparisons = json.loads(Path(a.comparison_pairs).read_text(encoding="utf-8")) if a.comparison_pairs else ()
    return _emit(plan_test_inputs(
        json.loads(source), limit=a.limit, max_combinations=a.max_combinations,
        isolate_nulls=a.isolate_nulls, isolate_values=isolation, exclude=exclusions,
        priority_cases=priority_cases, pack_priority_cases=a.pack_priority_cases, priority_groups=priorities,
        comparison_pairs=comparisons, numeric_boundaries=boundaries, integer_boundary_ranges=integer_ranges,
    ))


def cmd_python_mapping_null_variants(a) -> int:
    from marshal_core.review_python_boundaries import python_mapping_null_variants

    source = sys.stdin.read() if a.source == "-" else Path(a.source).read_text(encoding="utf-8")
    fields = json.loads(Path(a.fields).read_text(encoding="utf-8"))
    domain = json.loads(Path(a.domain).read_text(encoding="utf-8"))
    return _emit(python_mapping_null_variants(
        source, a.function, fields, domain, limit=a.limit, max_combinations=a.max_combinations,
    ))


def cmd_continue_test_inputs(a) -> int:
    from marshal_core.review_test_inputs import continue_priority_inputs

    source = sys.stdin.read() if a.domain == "-" else Path(a.domain).read_text(encoding="utf-8")
    targets = json.loads(Path(a.priority_cases).read_text(encoding="utf-8"))
    observations = json.loads(Path(a.observations).read_text(encoding="utf-8"))
    exclusions = json.loads(Path(a.exclude).read_text(encoding="utf-8")) if a.exclude else ()
    return _emit(continue_priority_inputs(
        json.loads(source), priority_cases=targets, observations=observations,
        limit=a.limit, max_combinations=a.max_combinations, exclude=exclusions,
    ))


def cmd_fixture_feedback(a) -> int:
    from marshal_core.review_value_fixtures import ValueFixtureSet, build_value_fixture_feedback

    diff = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text(encoding="utf-8")
    fixtures = ValueFixtureSet.model_validate_json(Path(a.fixtures).read_bytes())
    return _emit(build_value_fixture_feedback(diff, fixtures))


def cmd_python_default_variants(a) -> int:
    from marshal_core.review_python_boundaries import python_default_variants

    base = Path(a.base).read_text(encoding="utf-8")
    head = Path(a.head).read_text(encoding="utf-8")
    return _emit(python_default_variants(base, head, a.function))


def _python_witness_report(a, discover):
    from marshal_core.review_python_calls import python_source_signature

    base, head = (
        python_source_signature(Path(path).read_text(encoding="utf-8"), a.function)
        for path in (a.base, a.head)
    )
    return _emit([
        {**witness, "shape": witness["shape"].model_dump(mode="json")}
        for witness in discover(base, head)
    ])


def cmd_python_keyword_witnesses(a) -> int:
    from marshal_core.review_python_calls import python_keyword_witnesses

    return _python_witness_report(a, python_keyword_witnesses)


def cmd_python_positional_witnesses(a) -> int:
    from marshal_core.review_python_calls import python_positional_witnesses

    return _python_witness_report(a, python_positional_witnesses)


def cmd_python_callsite_shapes(a) -> int:
    from marshal_core.review_python_calls import python_callsite_shapes

    bindings = json.loads(Path(a.unpack_bindings).read_text(encoding="utf-8")) if a.unpack_bindings else None
    report = python_callsite_shapes(
        Path(a.source).read_text(encoding="utf-8"), a.caller, a.callee,
        implicit_positional=a.implicit_positional, unpack_bindings=bindings,
    )
    return _emit({
        **report,
        "calls": [{**site, "shape": site["shape"].model_dump(mode="json")} for site in report["calls"]],
    })


def cmd_plan_test_pairs(a) -> int:
    from marshal_core.review_test_inputs import plan_test_input_pairs, plan_test_input_variants

    source = sys.stdin.read() if a.domain == "-" else Path(a.domain).read_text(encoding="utf-8")
    variants = json.loads(Path(a.variants).read_text(encoding="utf-8"))
    if not isinstance(variants, dict):
        raise ValueError("variants must be a JSON object")
    if variants.keys() == {"field", "reference", "candidate"}:
        if a.allow_omission:
            raise ValueError("--allow-omission requires reference and candidate objects")
        plan = plan_test_input_pairs
    elif variants.keys() == {"reference", "candidate"}:
        plan = plan_test_input_variants
        variants["allow_omission"] = a.allow_omission
    else:
        raise ValueError("variants must have reference and candidate keys and an optional field key")
    isolation = json.loads(Path(a.isolate_values).read_text(encoding="utf-8")) if a.isolate_values else None
    boundaries = json.loads(Path(a.numeric_boundaries).read_text(encoding="utf-8")) if a.numeric_boundaries else None
    integer_ranges = json.loads(Path(a.integer_boundary_ranges).read_text(encoding="utf-8")) if a.integer_boundary_ranges else None
    exclusions = json.loads(Path(a.exclude).read_text(encoding="utf-8")) if a.exclude else ()
    priority_cases = json.loads(Path(a.priority_cases).read_text(encoding="utf-8")) if a.priority_cases else ()
    comparisons = json.loads(Path(a.comparison_pairs).read_text(encoding="utf-8")) if a.comparison_pairs else ()
    return _emit(plan(
        json.loads(source), **variants, limit=a.limit, max_combinations=a.max_combinations,
        isolate_values=isolation, priority_cases=priority_cases, pack_priority_cases=a.pack_priority_cases,
        numeric_boundaries=boundaries, integer_boundary_ranges=integer_ranges,
        comparison_pairs=comparisons, exclude=exclusions,
    ))


def cmd_checks_values(a) -> int:
    from pydantic import TypeAdapter
    from marshal_core.review_values import (
        EquivalenceCheck, ExceptionCheck, NumericRelationCheck, ValueCheck, value_check_evidence,
    )

    diff = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text(encoding="utf-8")
    checks = TypeAdapter(list[ValueCheck | ExceptionCheck | EquivalenceCheck | NumericRelationCheck]).validate_json(
        Path(a.observations).read_bytes(),
    )
    evidence = value_check_evidence(
        diff, checks, base_revision=a.base_revision, head_revision=a.head_revision,
        definition_sha256=a.definition_sha256,
    )
    return _emit(evidence.model_dump())


def cmd_checks_value_runs(a) -> int:
    from marshal_core.review_values import ValueRun, merge_value_runs

    diff = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text(encoding="utf-8")
    base, head = (ValueRun.model_validate_json(Path(report).read_bytes())
                  for report in (a.base_report, a.head_report))
    return _emit(merge_value_runs(diff, base, head).model_dump())


def cmd_review_verify(a) -> int:
    # ③ 对抗式验证二段: 按 skeptic 投票裁决每条发现 (default-to-refute)。
    # --run-id: ⑧ 顺手把每条发现的裁决链落 review trace (不带则行为不变, 纯函数)。
    items = json.loads(a.votes_json)
    keys = [item.get("key") for item in items]
    if any(not isinstance(key, str) or not key for key in keys):
        raise ValueError("every review finding must have a non-empty key")
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate review finding key in review-verify input")
    out = verify_findings(items)
    if a.run_id is not None:
        details = ({d["key"]: d for d in json.loads(a.findings_json)}
                   if a.findings_json else {})
        bucket = {row["key"]: name
                  for name in ("survived", "killed", "unverified")
                  for row in out[name]}
        findings = []
        for it in items:
            key = it.get("key") or ""
            d = details.get(key, {})
            findings.append({
                "run_id": a.run_id, "key": key,
                "severity": it.get("severity", ""),
                "votes": it.get("votes", []) or [],
                "quorum_verdict": bucket.get(key, ""),
                "title": d.get("title", ""), "claim": d.get("claim", ""),
                "location": d.get("location", ""), "lens": d.get("lens", ""),
            })
        s = _session()
        try:
            Store(s).record_findings(findings)
        finally:
            s.close()
    return _emit(out)


def _detect_skill_rev() -> str:
    # prompt-as-program: record the full checkout revision and flag tracked or
    # untracked skill files as dirty provenance.
    root = Path(__file__).resolve().parents[2]
    try:
        rev = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        if rev.returncode != 0 or not rev.stdout.strip():
            return ""
        dirty = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain",
             "--untracked-files=all", "--",
             ".agents/skills/marshal", ".claude/skills/marshal"],
            capture_output=True, text=True, timeout=10)
        suffix = "-dirty" if dirty.stdout else ""
        return rev.stdout.strip() + suffix
    except Exception:
        return ""


def _optional_json_list(raw: str, field: str):
    if not raw:
        return None
    value = json.loads(raw)
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a JSON list")
    return value

def cmd_review_run_open(a) -> int:
    # ⑧ 开一次 review trace run: 落 provenance, 返回 run_id 供后续 review-verify 关联。
    skill_rev = a.skill_rev or _detect_skill_rev()
    s = _session()
    try:
        run = Store(s).open_review_run(
            change_ref=a.change_ref, repo=a.repo, mode=a.mode,
            host=a.host, model=a.model, skill_rev=skill_rev,
            context_ref=a.context_ref,
            expected_lenses=_optional_json_list(a.expected_lenses_json, "expected_lenses"),
            expected_commands=_optional_json_list(a.expected_commands_json, "expected_commands"),
            expected_external_scans=_optional_json_list(
                a.expected_external_scans_json, "expected_external_scans"))
        return _emit({"run_id": run.id, "skill_rev": skill_rev, "status": run.status})
    finally:
        s.close()


def cmd_review_run_close(a) -> int:
    """Close a trace only after recording its reproducible evidence manifest."""
    manifest = json.loads(a.evidence_json)
    s = _session()
    try:
        run = Store(s).close_review_run(a.run_id, a.status, manifest)
        return _emit({"run_id": run.id, "status": run.status,
                      "evidence": run.evidence or {}})
    finally:
        s.close()


def cmd_review_run_show(a) -> int:
    s = _session()
    try:
        return _emit(Store(s).review_run_snapshot(a.run_id))
    finally:
        s.close()


def cmd_finding_verdict(a) -> int:
    # ⑧ 人类终审补录 — trace 数据的金标注出口。
    s = _session()
    try:
        f = Store(s).set_human_verdict(a.finding_id, a.verdict, a.note)
        return _emit({"finding_id": f.id, "human_verdict": f.human_verdict})
    except ValueError as e:
        return _fail(str(e))
    finally:
        s.close()


def cmd_refute_lenses(a) -> int:
    # ③ 二段 skeptic 视角多样化: 给 N 个 skeptic 轮转分配互异 refute lens (领域无关)。
    return _emit({"count": a.count, "lenses": assign_refute_lenses(a.count)})


def cmd_review_lenses(a) -> int:
    # ③ 发出聚焦 review 视角集 (name+prompt): pack review_plan (tier 基集 + 路径触发) +
    # security-hazard 视角 + 可选 ratchet 探针 (--ratchet-top N>0 = deep 模式)。让 review
    # 步确定性拿到 prompt, 不靠 skill 脑补;deep 据此 scout→prove。
    scope = {"repo": a.repo, "diff_paths": a.paths, "labels": a.labels or []}
    base = _PACK.review_plan(scope)
    hazards = [{"name": f"security-hazard:{h['id']}", "prompt": h["prompt"]}
               for h in _PACK.security_hazards(scope)]
    ratchet = []
    if a.ratchet_top and a.ratchet_top > 0:
        s = _session()
        try:
            rows = [{"root_cause_class": e.root_cause_class,
                     "description": e.description, "change_ref": e.change_ref}
                    for e in Store(s).list_escapes(domain_pack=a.ratchet_domain_pack)]
        finally:
            s.close()
        ratchet = [{"name": lp["name"], "prompt": lp["prompt"]}
                   for lp in ratchet_lenses(rows, max_lenses=a.ratchet_top)]
    out = {"base": base, "hazards": hazards, "ratchet": ratchet,
           "all": base + hazards + ratchet}
    # 空逃逸史是完整的“没有历史探针”结果，不是工具失败。deep 可用通用 fallback
    # lenses 补足 scout 多样性，同时如实呈现没有 ratchet 样本。
    if a.ratchet_top and a.ratchet_top > 0 and not ratchet:
        out["ratchet_note"] = (
            "ratchet requested but 0 historical probes were available "
            "(empty escape DB / domain_pack)"
        )
    if not a.paths:
        out["paths_note"] = "no --paths: only tier base lenses (no path-triggered views)"
    return _emit(out)


def cmd_ratchet_lenses(a) -> int:
    # ③ (deep) 把逃逸历史投成定向 review 视角: 每个复发根因类 = 一条"是否重新引入"探针。
    s = _session()
    try:
        escs = Store(s).list_escapes(domain_pack=a.domain_pack)
        rows = [{"root_cause_class": e.root_cause_class, "description": e.description,
                 "change_ref": e.change_ref} for e in escs]
        lenses = ratchet_lenses(rows, max_lenses=a.max_lenses,
                                samples_per_class=a.samples)
        return _emit({"count": len(lenses), "escapes": len(rows), "lenses": lenses})
    finally:
        s.close()


def cmd_spec_source(a) -> int:
    # 把 spec_ref 标签 (如 CIP-3 / WP) 解析到正文源 (repo + path_glob),供 skill JIT 读取。
    return _emit({"ref": a.ref, "source": _PACK.resolve_spec_ref(a.ref)})


def cmd_spec_requirements(a) -> int:
    # ⑤: 解析一个 spec_ref 的正文,抽 RFC2119 候选 requirement (要求级 conformance 分母侧)。
    import glob
    src = _PACK.resolve_spec_ref(a.ref)
    if src is None:
        return _fail(f"unresolvable spec_ref: {a.ref}")
    hits = sorted(glob.glob(os.path.join(a.spec_root, src["path_glob"])))
    if not hits:
        return _fail(f"spec source not found: {os.path.join(a.spec_root, src['path_glob'])}")
    with open(hits[0], encoding="utf-8") as fh:
        reqs = _PACK.parse_spec_requirements(fh.read())
    levels = {"must": 0, "should": 0, "may": 0}
    for r in reqs:
        levels[r["level"]] += 1
    return _emit({"ref": a.ref, "source": os.path.relpath(hits[0], a.spec_root),
                  "counts": levels, "total": len(reqs), "requirements": reqs})


def cmd_conformance(a) -> int:
    # ⑤ conformance 矩阵: spec → 覆盖它的不变量。可选 --spec-root 枚举全 CIP 集,
    # 算出未被任何不变量覆盖的 CIP (gap),即 §7 conformance% 的分母侧。
    matrix = _PACK.conformance_matrix()
    out = {"covered": matrix, "specs_covered": sorted(matrix)}
    if a.spec_root:
        import glob
        import re as _re
        cip_dir = os.path.join(a.spec_root, "docs", "cips")
        per_cip = []
        for f in glob.glob(os.path.join(cip_dir, "cip-*.md")):
            m = _re.match(r"cip-(\d+)-", os.path.basename(f))
            if not m:
                continue
            ref = f"CIP-{int(m.group(1))}"
            with open(f, encoding="utf-8") as fh:
                musts = sum(1 for r in _PACK.parse_spec_requirements(fh.read())
                            if r["level"] == "must")
            per_cip.append({"cip": ref, "must_requirements": musts,
                            "invariants": len(matrix.get(ref, [])),
                            "covered": ref in matrix})
        all_cips = {c["cip"] for c in per_cip}
        covered_cips = {c["cip"] for c in per_cip if c["covered"]}
        uncovered = sorted(all_cips - covered_cips, key=lambda s: int(s.split("-")[1]))
        pct = round(100 * len(covered_cips) / len(all_cips), 1) if all_cips else 0.0
        # 排序: 欠覆盖优先 (无不变量在前, 然后 MUST 越多越靠前) —— 即最该补的网眼。
        per_cip.sort(key=lambda c: (c["invariants"] > 0, -c["must_requirements"]))
        out["cip_total"] = len(all_cips)
        out["cip_covered"] = len(covered_cips)
        out["cip_uncovered"] = uncovered
        out["cip_conformance_pct"] = pct
        out["per_cip"] = per_cip
    return _emit(out)


def cmd_invariants(a) -> int:
    scope = {"repo": a.repo, "diff_paths": a.paths}
    invs = _PACK.list_invariants(scope)
    return _emit([
        {"id": i.id, "severity": i.severity, "executor_kind": i.executor_kind,
         "location_repo": i.location_repo, "location_path": i.location_path,
         "location_test": i.location_test, "run_command": i.run_command}
        for i in invs
    ])


def cmd_ratchet_open(a) -> int:
    s = _session()
    try:
        esc = Store(s).open_escape(
            id=a.escape_id, description=a.desc, root_cause_class=a.root_cause,
            change_ref=a.change_ref, missed_by_run_id=a.missed_by_run)
        return _emit({"escape_id": esc.id})
    finally:
        s.close()


def cmd_ratchet_close(a) -> int:
    if not a.spawned_check:
        return _fail("spawned_check is required to close an escape (棘轮纪律)")
    inv = json.loads(a.inv_json)
    inv.setdefault("domain_pack", "cowboy")  # InvariantRegistry.domain_pack 非空
    # 知识核只存引用(repo+path+test-name),不存可执行命令(spec §3.4);
    # 丢弃 InvariantDef 上有、但 InvariantRegistry 表没有的字段(如 run_command)。
    _REGISTRY_FIELDS = {"id", "domain_pack", "domain", "spec_ref", "executor_kind",
                        "location_repo", "location_path", "location_test", "severity",
                        "status"}
    inv = {k: v for k, v in inv.items() if k in _REGISTRY_FIELDS}
    s = _session()
    try:
        store = Store(s)
        store.close_escape_with_invariant(
            a.escape_id, spawned_check=a.spawned_check, invariant=inv,
            fix_ref=a.fix_ref)
        return _emit({"ok": True, "escape_id": a.escape_id,
                      "spawned_check": a.spawned_check})
    finally:
        s.close()


def cmd_gate_record(a) -> int:
    gates = json.loads(a.evidence_json)
    s = _session()
    try:
        store = Store(s)
        run = store.record_gate_run(change_ref=a.change_ref, job_id=a.change_ref,
                                    verdict=a.verdict, evidence={"gates": gates})
        store.audit(event="gate_decision", actor="marshal-skill",
                    decision=a.verdict, refs={"change_ref": a.change_ref})
        return _emit({"run_id": run.id})
    finally:
        s.close()


def cmd_metrics(a) -> int:
    # ⑦ 从知识核聚合方法论指标 (按需报告)。
    s = _session()
    try:
        return _emit(Store(s).metrics())
    finally:
        s.close()


def _verify_anchor(inv, repo_root: Path) -> tuple[bool, str]:
    """Run an invariant's anchor `run_command` in its repo checkout; green iff the
    process exits 0 AND ≥1 test actually ran/passed (a `running 0 tests` / 0-passed
    result is a false green — the very phantom the pending flag guards against)."""
    if not inv.run_command:
        return False, "no run_command"
    if not repo_root.is_dir():
        return False, f"repo checkout missing: {repo_root}"
    try:
        p = subprocess.run(inv.run_command, cwd=str(repo_root),
                           capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"exec error: {e}"
    out = p.stdout + p.stderr
    m = re.search(r"result: ok\. (\d+) passed", out)
    if p.returncode == 0 and m and int(m.group(1)) >= 1:
        return True, f"{m.group(1)} passed"
    return False, f"exit={p.returncode}" + (f" ({m.group(1)} passed)" if m else " (no passing test)")


def cmd_reconcile_invariants(a) -> int:
    """Seed catalog invariants the demand-driven DB registry is missing, so every
    audited repo reads its real coverage instead of 0. Dry-run by default."""
    import marshal_core.pr_inbox as pr_inbox
    defs = _PACK.all_invariant_defs()
    workspace = Path(a.workspace)
    roots = _parse_repo_roots(a.repo_root)

    def _root(repo):
        return Path(roots[repo]) if repo in roots else workspace / repo

    allow_ids = None
    verify = {}
    if a.verify:
        s0 = _session()
        try:
            existing = {r["id"] for r in Store(s0).invariant_rows()}
        finally:
            s0.close()
        allow_ids = set()
        for d in defs:
            if getattr(d, "pending", False) or d.id in existing:
                continue
            ok, detail = _verify_anchor(d, _root(d.location_repo))
            verify[d.id] = {"green": ok, "detail": detail}
            if ok:
                allow_ids.add(d.id)

    s = _session()
    try:
        st = Store(s)
        plan = st.reconcile_invariants(
            defs, domain_pack=a.domain_pack, apply=a.apply, allow_ids=allow_ids)
        db_repos = {r["repo"] for r in st.invariant_rows()}
    finally:
        s.close()

    # 结构性缺口:被审计 (bound) 但 catalog **和** DB 都一条不变量都没有的 repo —— 真空白,
    # 只能人工 onboard (加分类规则 + hand-seed 锚定真实测试 + 进 inbox)。DB 里有 ratchet
    # 行但 catalog 无条目的 repo (如 marshal/runner) 不算空白,故也从 db_repos 扣除。
    catalog_repos = {d.location_repo for d in defs}
    bound = {repo for _, repo in pr_inbox.bound_repos()}
    coverage_gaps = sorted(bound - catalog_repos - db_repos)

    return _emit({
        "applied": a.apply, "verified": a.verify,
        "counts": {k: len(v) for k, v in plan.items()},
        "plan": plan,
        "verify": verify,
        "coverage_gaps_no_invariant": coverage_gaps,
    })


def _parse_repo_roots(specs):
    """--repo-root repo=path 列表 → dict;缺 '=' 给清晰报错 (与其它命令风格一致)。"""
    roots = {}
    for kv in (specs or []):
        if "=" not in kv:
            raise ValueError(f"--repo-root expects repo=path, got: {kv}")
        repo, path = kv.split("=", 1)
        roots[repo] = path
    return roots


def _require_derive_paths(a):
    """Validate derive-command path inputs (concepts-dir + user-provided repo-root
    paths). Typo → hard fail, never a silently-wrong signal (Marshal N1). Returns roots."""
    if not Path(a.concepts_dir).is_dir():
        raise ValueError(f"--concepts-dir not a directory: {a.concepts_dir}")
    roots = _parse_repo_roots(a.repo_root)
    for repo, path in roots.items():
        if not Path(path).is_dir():
            raise ValueError(f"--repo-root path not a directory: {repo}={path}")
    return roots


def cmd_concept_tree(a) -> int:
    roots = _require_derive_paths(a)           # fail-fast on typo'd paths (Marshal N1)
    with isolated_store(a.concepts_dir, a.domain_pack, roots) as store:
        return _emit(store.concept_tree(a.domain_pack))


def cmd_concept_list(a) -> int:
    roots = _require_derive_paths(a)
    with isolated_store(a.concepts_dir, a.domain_pack, roots) as store:
        return _emit([{"id": c.id, "importance": c.importance, "confidence": c.confidence,
                       "doc_only": c.doc_only, "parent_id": c.parent_id}
                      for c in store.list_concepts(a.domain_pack)])


def cmd_onboard_estimate(a) -> int:
    if not Path(a.repo).is_dir():                # typo → $0 是误导性的成本门, 先挡住
        return _fail(f"--repo not a directory: {a.repo}")
    return _emit(estimate_cost(a.repo))


def cmd_onboard_detect(a) -> int:
    if not Path(a.repo).is_dir():
        return _fail(f"--repo not a directory: {a.repo}")
    return _emit(detect_repo(a.repo))


def cmd_onboard_report(a) -> int:
    # 只读信号报告 → 隔离内存 DB(深审 F1: 不 mutate 共享缓存)。路径 typo 仍 fail-fast:
    # typo 的 concepts-dir/repo-root 会让 verify_anchors 全失败 → 每个高重要性概念被误报成
    # unanchored_high(报告头号债信号被静默反转)—— _require_derive_paths 已含该校验。
    roots = _require_derive_paths(a)
    with isolated_store(a.concepts_dir, a.domain_pack, roots) as store:
        return _emit(tech_debt_signals(store, a.domain_pack))


def cmd_plan_cost(a) -> int:
    if not Path(a.touches).is_file():
        return _fail(f"--touches not a file: {a.touches}")
    with open(a.touches, encoding="utf-8") as f:
        touches = json.load(f)
    return _emit(plan_review(a.concepts_dir, _parse_repo_roots(a.repo_root),
                             a.domain_pack, touches))


def _git_output(repo_root: Path, *args: str) -> str:
    import subprocess

    proc = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise ValueError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _untracked_patch(repo_root: Path, rel_path: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "diff", "--no-index", "--binary",
         "--no-ext-diff", "--no-textconv", "--no-color", "--", "/dev/null", rel_path],
        cwd=repo_root, capture_output=True, text=True,
    )
    if proc.returncode not in (0, 1) or (proc.stderr and not proc.stdout):
        raise ValueError(f"git diff failed for {rel_path}: {proc.stderr.strip()}")
    return proc.stdout


def _default_worktree_base(repo_root: Path) -> tuple[str, str]:
    """Find an auditable comparison base without silently falling back to HEAD."""
    remote_refs = _git_output(
        repo_root,
        "for-each-ref",
        "--format=%(refname:short)",
        "refs/remotes",
    ).splitlines()
    local_refs = _git_output(
        repo_root,
        "for-each-ref",
        "--format=%(refname:short)",
        "refs/heads",
    ).splitlines()
    try:
        current_branch = _git_output(repo_root, "symbolic-ref", "--short", "HEAD").strip()
    except ValueError:
        current_branch = ""

    candidates = [ref for ref in remote_refs if ref.endswith("/HEAD")]
    for branch_name in ("main", "devnet", "master", "trunk"):
        candidates.extend(ref for ref in remote_refs if ref.endswith(f"/{branch_name}"))
        candidates.extend(
            ref for ref in local_refs
            if ref == branch_name and ref != current_branch
        )

    for ref in dict.fromkeys(candidates):
        try:
            base = _git_output(repo_root, "merge-base", "HEAD", ref).strip()
        except ValueError:
            continue
        if base:
            return base, ref
    raise ValueError(
        "cannot determine review base; pass --base or configure a remote default "
        "branch (remote HEAD, main, devnet, master, or trunk)"
    )


def cmd_worktree_diff(a) -> int:
    """Collect one coherent local diff including committed, dirty, and untracked files."""
    repo_root = Path(a.repo_root).resolve()
    if not (repo_root / ".git").exists():
        return _fail(f"--repo-root is not a git checkout: {repo_root}")
    try:
        head = _git_output(repo_root, "rev-parse", "HEAD").strip()
        base = a.base
        if base:
            base = _git_output(repo_root, "rev-parse", f"{base}^{{commit}}").strip()
            base_source = "explicit"
        else:
            base, base_source = _default_worktree_base(repo_root)

        tracked_raw = _git_output(repo_root, "diff", "--name-only", "-z", base, "--")
        untracked_raw = _git_output(
            repo_root, "ls-files", "--others", "--exclude-standard", "-z"
        )
        tracked_paths = [p for p in tracked_raw.split("\0") if p]
        untracked_paths = [p for p in untracked_raw.split("\0") if p]
        paths = list(dict.fromkeys([*tracked_paths, *untracked_paths]))
        tracked_diff = _git_output(repo_root, "diff", "--binary", base, "--")
        untracked_diff = "".join(_untracked_patch(repo_root, p) for p in untracked_paths)
        dirty = bool(
            _git_output(repo_root, "status", "--porcelain", "--untracked-files=normal")
        )
    except (OSError, ValueError) as e:
        return _fail(str(e))

    return _emit({
        "repo_root": str(repo_root),
        "base": base,
        "base_source": base_source,
        "head": head,
        "change_ref": f"{head}+worktree" if dirty else head,
        "dirty": dirty,
        "invariant_checkout": "worktree" if dirty else "head",
        "tracked_paths": tracked_paths,
        "untracked_paths": untracked_paths,
        "paths": paths,
        "diff_text": tracked_diff + untracked_diff,
    })


def cmd_setup(a) -> int:
    marshal_home = _marshal_home().resolve()
    user_home = Path(os.path.expanduser("~"))
    hosts = tuple(dict.fromkeys(a.host or _SKILL_HOSTS))

    install_plan = []
    missing = []
    for host in hosts:
        source_root, install_root = _SKILL_HOSTS[host]
        for name in _SKILLS_BY_HOST[host]:
            source = marshal_home / source_root / name
            link = user_home / install_root / name
            if not (source / "SKILL.md").is_file():
                missing.append(str(source / "SKILL.md"))
            install_plan.append((host, name, source, link))
    if missing:
        return _fail("missing bundled skill(s): " + ", ".join(missing))

    # Each destination is independent: a Codex conflict must not regress the legacy
    # Claude install path. The lock keeps concurrent setup processes from observing
    # and then rolling back each other's links.
    installed = []
    conflicts = []
    errors = []
    try:
        with _setup_lock(user_home):
            for host, name, source, link in install_plan:
                parent = link.parent
                bad_parent = None
                while parent != user_home:
                    if ((parent.exists() or parent.is_symlink()) and not parent.is_dir()):
                        bad_parent = parent
                        break
                    parent = parent.parent
                if bad_parent is not None:
                    conflicts.append({"host": host, "name": name, "path": str(link),
                                      "reason": f"parent is not a directory: {bad_parent}"})
                    continue

                if _symlink_points_to(link, source):
                    status = "unchanged"
                elif _marshal_checkout_for_skill_link(link, host, name) is not None:
                    try:
                        _replace_skill_link(link, source)
                    except OSError as e:
                        errors.append({"host": host, "name": name, "path": str(link),
                                       "reason": str(e)})
                        continue
                    status = "migrated"
                elif link.is_symlink() or link.exists():
                    conflicts.append({"host": host, "name": name, "path": str(link),
                                      "reason": "destination is not managed by Marshal"})
                    continue
                else:
                    try:
                        link.parent.mkdir(parents=True, exist_ok=True)
                        link.symlink_to(source, target_is_directory=True)
                    except OSError as e:
                        errors.append({"host": host, "name": name, "path": str(link),
                                       "reason": str(e)})
                        continue
                    status = "linked"
                installed.append({"host": host, "name": name, "symlink": str(link),
                                  "target": str(source), "status": status})
    except OSError as e:
        return _fail(f"could not install skill links: {e}")

    try:
        import marshal_pack_cowboy.pack  # noqa: F401
        import_ok = True
    except Exception:
        import_ok = False

    zizmor = _resolve_zizmor(None)
    hints = []
    if not import_ok:
        hints.append("run: pip install -e . in marshal venv")
    if zizmor is None:
        hints.append("CI gate degraded: install zizmor — `pip install -e .[ci]` "
                     "(or pip install zizmor) in the marshal venv")
    # Preserve the original fields for callers that consumed the Claude-only response.
    legacy = next((item for item in installed
                   if item["host"] == "claude" and item["name"] == "marshal"), None)
    ok = not conflicts and not errors
    payload = {"ok": ok,
               "symlink": legacy["symlink"] if legacy else None,
               "target": legacy["target"] if legacy else None,
               "installed": installed,
               "conflicts": conflicts,
               "errors": errors,
               "import_ok": import_ok, "zizmor": zizmor or "MISSING",
               "hint": "; ".join(hints) or None}
    if not ok:
        payload["error"] = (
            "some skill destinations could not be installed; "
            "safe destinations were preserved"
        )
        print(json.dumps(payload, ensure_ascii=False))
        return 1
    return _emit(payload)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="marshal")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("classify")
    c.add_argument("--repo", required=True)
    c.add_argument("--paths", nargs="*", default=[])
    c.add_argument("--diff-text", dest="diff_text", default="")
    c.add_argument("--labels", nargs="*", default=[])
    c.add_argument("--workflow-file", dest="workflow_files", action="append", default=[],
                   help="repeatable repo_path=localfile; whole .github/workflows content "
                        "for the CI threat model (P2 — sees constructs outside the diff)")
    c.set_defaults(func=cmd_classify)

    cs = sub.add_parser("ci-scan")
    cs.add_argument("--paths", nargs="*", default=[],
                    help="workflow files to audit with zizmor")
    cs.add_argument("--zizmor-bin", dest="zizmor_bin", default=None,
                    help="zizmor binary (default: zizmor on PATH)")
    cs.add_argument("--timeout", type=int, default=120)
    cs.set_defaults(func=cmd_ci_scan)

    iv = sub.add_parser("invariants")
    iv.add_argument("--repo", required=True)
    iv.add_argument("--paths", nargs="*", default=[])
    iv.set_defaults(func=cmd_invariants)

    rq = sub.add_parser("review-quorum")
    rq.add_argument("--findings-json", dest="findings_json", required=True)
    rq.add_argument("--quorum", type=int, default=2)
    rq.add_argument("--proximity", type=int, default=10,
                    help="merge same-file findings within N lines (0 = exact-line only)")
    rq.set_defaults(func=cmd_review_quorum)

    from marshal_core.review_api import LENSES

    api = sub.add_parser("review-api", help="review a supplied patch with an API-key model")
    api.add_argument("diff", help="unified diff path or - for stdin")
    api.add_argument("--context", help="optional source excerpts")
    inputs = api.add_mutually_exclusive_group()
    inputs.add_argument("--observations", help="patch-bound JSON base/head observations to send to the model")
    inputs.add_argument("--value-fixtures", help="evaluate paired JSON fixtures and link their observations")
    inputs.add_argument("--evidence-bundle", help="patch-bound JSON source, dependency and runtime evidence")
    api.add_argument("--checks", action="append", help="JSON base/head check comparisons; may be repeated")
    api.add_argument("--model", help="model ID (defaults to MARSHAL_MODEL)")
    api.add_argument("--base-url", help="Chat Completions base URL (defaults to MARSHAL_API_BASE_URL)")
    api.add_argument("--lens", action="append", choices=tuple(LENSES),
                     help="repeat to select perspectives; default runs all")
    api.add_argument("--max-input-chars", type=int, default=95_000)
    api.add_argument("--max-output-tokens", type=int, default=4700)
    api.add_argument("--review-timeout", type=float,
                     help="total review time in seconds, enabling one shared provider recovery attempt")
    api.add_argument("--scope", choices=("patch", "file", "hunk"), default="patch")
    api.add_argument("--max-calls", type=int, default=12)
    reasoning = api.add_mutually_exclusive_group()
    reasoning.add_argument("--disable-thinking", action="store_true",
                           help="disable thinking using the provider's request field")
    reasoning.add_argument("--reasoning-effort", choices=("minimal", "low", "medium", "high"),
                           help="reasoning effort to request from the selected model")
    api.add_argument("--trace-edge-cases", action="store_true",
                     help="ask the edge-case lens for explicit base/head behavior comparisons")
    api.add_argument("--prioritize-impact", action="store_true",
                     help="prioritize high-impact functional failures")
    api.add_argument("--explain-measured-regressions", action="store_true",
                     help="explain and cite fixtures that pass on base and fail on head")
    api.add_argument("--recheck-empty", action="store_true",
                     help="recheck changed branches and state transitions when the review returns no findings")
    api.set_defaults(func=cmd_review_api)

    git_review = sub.add_parser("review-git", help="investigate and review a local Git revision pair with an API-key model")
    git_review.add_argument("checkout", help="local Git checkout")
    git_review.add_argument("base", help="Git base revision")
    git_review.add_argument("head", help="Git head revision")
    git_review.add_argument("--value-fixtures", help="paired JSON results bound to the resolved Git revisions and diff")
    git_review.add_argument("--model", help="model ID (defaults to MARSHAL_MODEL)")
    git_review.add_argument("--base-url", help="Chat Completions base URL (defaults to MARSHAL_API_BASE_URL)")
    git_review.add_argument("--max-calls", type=int, default=3,
                            help="model calls for the planned review, excluding one shared recovery attempt")
    git_review.add_argument("--scenario-pass", action="store_true",
                            help="add one final review call tracing representative inputs on base and head")
    git_review.add_argument("--check-python-exception-flow", action="store_true",
                            help="attach evidence when a Python exception handler changes its control flow")
    git_review.add_argument("--npm-constructor-archive", action="append", type=Path, default=[],
                            help="attach constructor evidence from a local npm archive matched to the head lockfile")
    git_review.add_argument("--typeorm-archive", action="append", type=Path, default=[],
                            help="verify changed PostgreSQL column types with a local TypeORM npm archive")
    git_review.add_argument("--function-source", action="store_true",
                            help="permit bounded enclosing-function source lookups during Python and JS/TS review")
    git_review.add_argument("--trace-workflows", action="store_true",
                            help="follow ordinary workflows with paired base/head source lookups")
    git_review.add_argument("--check-async-state", action="store_true",
                            help="attach pinned JS/TS source for timeouts and state handoffs")
    git_review.add_argument("--check-js-source-contracts", action="store_true",
                            help="attach pinned JS/TS category and value-conversion source contracts")
    git_review.add_argument("--max-input-chars", type=int, default=95_000)
    git_review.add_argument("--max-output-tokens", type=int, default=4700)
    git_review.add_argument("--review-timeout", type=float, default=300,
                            help="seconds for review requests and one recovery attempt, with time reserved for final review")
    git_review.add_argument("--check-native-contracts", action="store_true",
                            help="include measured C, Rust YAML, Go numeric, and Markdown parser behavior")
    git_review.add_argument("--check-finding-examples", action="store_true",
                            help="check Python signatures and supported JavaScript string examples in findings")
    git_review.add_argument("--check-stdlib", action="store_true",
                            help="include measured standard-library examples from the review host")
    git_review.add_argument("--check-css-contracts", action="store_true",
                            help="attach measured browser behavior for matching CSS changes")
    git_review.add_argument("--compact-binary-headers", action="store_true",
                            help="send a reversible inventory of repetitive binary diff headers")
    git_review.add_argument("--check-stdlib-call-context", action="store_true",
                            help="include unchanged library calls and tuple ordering context in changed Python functions")
    git_review.add_argument("--split-large-patch", action="store_true",
                            help="review oversized Git diffs in complete hunk groups within the call limit")
    git_review.add_argument("--split-change-inventory", action="store_true",
                            help="give split review groups a bounded inventory of changes in other groups")
    git_review.add_argument("--stdlib-python", type=Path, action="append", default=[],
                            help="absolute trusted Python executable for additional standard-library observations")
    git_review.add_argument("--fallback-model", help="backup model for a transient provider failure")
    git_review.add_argument("--fallback-base-url", help="backup HTTPS provider, using MARSHAL_FALLBACK_API_KEY")
    git_review.add_argument("--fallback-reasoning-effort", choices=("minimal", "low", "medium", "high"),
                            help="reasoning effort for the backup provider")
    git_review.add_argument("--disable-thinking", action="store_true")
    git_review.add_argument("--dependency-source", action="append", default=[], metavar="PACKAGE=CHECKOUT",
                            help="local tagged dependency source, reusable across reviews")
    git_review.set_defaults(func=cmd_review_git)

    control_refs = sub.add_parser("review-control-references", help="check passing-control references in advisory decisions")
    control_refs.add_argument("report", help="JSON report from review-api or review-git")
    control_refs.add_argument("decisions", help="advisory decisions JSON")
    control_refs.set_defaults(func=cmd_review_control_references)

    package_entry = sub.add_parser("review-package-entry", help="verify reviewed ESM imports against a local npm archive")
    package_entry.add_argument("report", help="JSON report from review-git")
    package_entry.add_argument("archive", help="nominated npm .tgz for the selected release")
    package_entry.set_defaults(func=cmd_review_package_entry)

    package_constructor = sub.add_parser(
        "review-package-constructor", help="check constructor fallbacks against a pinned npm archive",
    )
    package_constructor.add_argument("source", help="local JavaScript or TypeScript consumer source")
    package_constructor.add_argument("archive", help="nominated npm .tgz for the selected release")
    package_constructor.add_argument("--integrity", required=True, help="archive integrity from the dependency lockfile")
    package_constructor.set_defaults(func=cmd_review_package_constructor)

    evidence = sub.add_parser("review-evidence", help="assemble pinned source and runtime observations")
    evidence.add_argument("diff", help="unified diff path or - for stdin")
    evidence.add_argument("manifest", help="JSON manifest of local checkouts and source selections")
    evidence.add_argument("--value-fixtures", help="patch-bound paired observations")
    evidence.set_defaults(func=cmd_review_evidence)

    junit = sub.add_parser("checks-junit", help="build patch-bound evidence from paired JUnit reports")
    junit.add_argument("diff", help="unified diff path or - for stdin")
    junit.add_argument("--base-report", required=True)
    junit.add_argument("--head-report", required=True)
    junit.add_argument("--base-revision", required=True)
    junit.add_argument("--head-revision", required=True)
    junit.add_argument("--definition-sha256", required=True,
                       help="hash identifying the shared test definitions, inputs and configuration")
    junit.add_argument("--base-not-applicable",
                       help="JSON array declaring tests for capabilities unavailable on base")
    junit.add_argument("--evidence-bundle", metavar="REPOSITORY",
                       help="emit a review-api evidence bundle with linked JUnit observations")
    junit.add_argument("--test-checkout", type=Path, help="local Git checkout containing the authored Python tests")
    junit.add_argument("--test-side", choices=("base", "head"),
                       help="revision used for the shared test definitions in both reports")
    junit.set_defaults(func=cmd_checks_junit)

    values = sub.add_parser("checks-values", help="check expected JSON values or equivalent paths")
    values.add_argument("diff", help="unified diff path or - for stdin")
    values.add_argument("observations", help="JSON array of value or path-equivalence checks")
    values.add_argument("--base-revision", required=True)
    values.add_argument("--head-revision", required=True)
    values.add_argument("--definition-sha256", required=True,
                        help="hash identifying the shared test definitions, inputs and configuration")
    values.set_defaults(func=cmd_checks_values)

    value_runs = sub.add_parser("checks-value-runs", help="join separate base and head value reports")
    value_runs.add_argument("diff", help="unified diff path or - for stdin")
    value_runs.add_argument("--base-report", required=True)
    value_runs.add_argument("--head-report", required=True)
    value_runs.set_defaults(func=cmd_checks_value_runs)

    value_trials = sub.add_parser("checks-value-trials", help="join independent value trials by ID")
    value_trials.add_argument("diff", help="unified diff path or - for stdin")
    value_trials.add_argument("--base-reports", required=True, help="JSON array of base trial reports")
    value_trials.add_argument("--head-reports", required=True, help="JSON array of head trial reports")
    value_trials.add_argument("--min-confirmations", type=int, default=2)
    value_trials.set_defaults(func=cmd_checks_value_trials)

    repeats = sub.add_parser("checks-repeat", help="combine independent paired check reports")
    repeats.add_argument("diff", help="unified diff path or - for stdin")
    repeats.add_argument("reports", nargs="+", help="JSON check evidence files")
    repeats.add_argument("--min-confirmations", type=int, default=2)
    condition_args = repeats.add_mutually_exclusive_group()
    condition_args.add_argument("--conditions", help="JSON array of predeclared labels in report order")
    condition_args.add_argument("--recorded-conditions", help="JSON per-check base/head condition observations")
    repeats.set_defaults(func=cmd_checks_repeat)

    python_boundaries = sub.add_parser("python-boundaries", help="find test input hints in Python source")
    python_boundaries.add_argument("source", help="Python source path or - for stdin")
    python_boundaries.add_argument("function", help="function, qualified method, or class in null mode")
    python_boundaries.add_argument("fields", help="JSON map of test input names to Python expressions")
    source_hint_mode = python_boundaries.add_mutually_exclusive_group()
    source_hint_mode.add_argument("--comparison-pairs", action="store_true",
                                  help="emit compared field pairs in place of literal cutoffs")
    source_hint_mode.add_argument("--extrema-comparison-pairs", action="store_true",
                                  help="also emit bound numeric operand pairs in min/max calls")
    source_hint_mode.add_argument("--null-inputs", action="store_true",
                                  help="emit null targets from a function or class declaration")
    source_hint_mode.add_argument("--mapping-null-inputs", action="store_true",
                                  help="emit explicit null for bound mapping presence checks and defaults")
    source_hint_mode.add_argument("--falsy-inputs", action="store_true",
                                  help="emit declared falsy values for bound truthiness checks")
    source_hint_mode.add_argument("--string-inputs", action="store_true",
                                  help="emit strings from comparisons and literal membership tests")
    source_hint_mode.add_argument("--guard-inputs", metavar="BASE_SOURCE",
                                  help="emit test combinations where matching if guards changed")
    source_hint_mode.add_argument("--guard-path-inputs", metavar="BASE_SOURCE",
                                  help="emit changes in guard outcomes under enclosing if/else conditions")
    source_hint_mode.add_argument("--changed-branch-inputs", metavar="BASE_SOURCE",
                                  help="emit inputs for changed statements under stable if/else conditions")
    source_hint_mode.add_argument("--new-guard-pairs", metavar="BASE_SOURCE",
                                  help="emit matched taken and bypass inputs for newly introduced exit guards")
    source_hint_mode.add_argument("--assignment-inputs", metavar="BASE_SOURCE",
                                  help="emit test combinations where matching local assignments changed")
    source_hint_mode.add_argument("--call-argument-inputs", metavar="BASE_SOURCE",
                                  help="emit test combinations where matched call arguments change value")
    source_hint_mode.add_argument("--mapping-access-inputs", metavar="BASE_SOURCE",
                                  help="emit missing-key inputs where matched dict accesses change requirements")
    source_hint_mode.add_argument("--return-inputs", metavar="BASE_SOURCE",
                                  help="emit declared inputs where comparable Python returns differ")
    python_boundaries.add_argument("--call-signatures",
                                   help="map callee names to ordered positional parameter names")
    python_boundaries.add_argument("--input-domain", "--guard-domain",
                                   help="finite input-domain JSON for base and head comparisons")
    python_boundaries.set_defaults(func=cmd_python_boundaries)

    defaults = sub.add_parser("python-default-variants", help="plan omitted versus explicit Python defaults")
    defaults.add_argument("base", help="base Python source path")
    defaults.add_argument("head", help="head Python source path")
    defaults.add_argument("function", help="function or qualified method")
    defaults.set_defaults(func=cmd_python_default_variants)

    mapping_variants = sub.add_parser("python-mapping-null-variants",
                                     help="plan omitted and explicitly null mapping keys")
    mapping_variants.add_argument("source", help="Python source path or - for stdin")
    mapping_variants.add_argument("function", help="function or qualified method")
    mapping_variants.add_argument("fields", help="JSON map of test input names to Python expressions")
    mapping_variants.add_argument("domain", help="JSON input domain with declared values")
    mapping_variants.add_argument("--limit", type=int, default=3)
    mapping_variants.add_argument("--max-combinations", type=int, default=4096)
    mapping_variants.set_defaults(func=cmd_python_mapping_null_variants)

    keywords = sub.add_parser("python-keyword-witnesses", help="find calls facing changed keyword binding")
    keywords.add_argument("base", help="base Python source path")
    keywords.add_argument("head", help="head Python source path")
    keywords.add_argument("function", help="function or qualified method")
    keywords.set_defaults(func=cmd_python_keyword_witnesses)

    positional = sub.add_parser("python-positional-witnesses", help="find calls with changed positional binding")
    positional.add_argument("base", help="base Python source path")
    positional.add_argument("head", help="head Python source path")
    positional.add_argument("function", help="function or qualified method")
    positional.set_defaults(func=cmd_python_positional_witnesses)

    callsites = sub.add_parser("python-callsite-shapes", help="extract call shapes from existing Python callers")
    callsites.add_argument("source", help="caller Python source path")
    callsites.add_argument("caller", help="function or qualified method containing the calls")
    callsites.add_argument("callee", help="exact identifier or dotted attribute used by the caller")
    callsites.add_argument("--implicit-positional", type=int, default=0,
                           help="receiver or previously bound positional arguments to include")
    callsites.add_argument("--unpack-bindings", help="JSON map from unpack locations to observed counts or keyword names")
    callsites.set_defaults(func=cmd_python_callsite_shapes)

    inputs = sub.add_parser("plan-test-inputs", help="select data for existing functional tests")
    inputs.add_argument("domain", help="JSON field-to-values map path or - for stdin")
    inputs.add_argument("--limit", type=int, default=6)
    inputs.add_argument("--max-combinations", type=int, default=4096)
    inputs.add_argument("--isolate-nulls", action="store_true",
                        help="test each declared null with peers from the first eligible case")
    inputs.add_argument("--isolate-values", help="JSON field-to-values map of isolated cases")
    inputs.add_argument("--exclude", help="JSON array of field combinations to exclude")
    inputs.add_argument("--priority-cases", help="JSON array of field-value combinations to try together")
    inputs.add_argument("--pack-priority-cases", action="store_true",
                        help="combine compatible priority cases within the input limit")
    inputs.add_argument("--priority-groups", help="JSON array of field groups to prioritize")
    inputs.add_argument("--comparison-pairs", help="JSON array of numeric field pairs to test near equality")
    inputs.add_argument("--numeric-boundaries", help="JSON map of numeric field cutoffs")
    inputs.add_argument("--integer-boundary-ranges", help="JSON map of inclusive integer ranges for generating cutoff neighbors")
    inputs.set_defaults(func=cmd_plan_test_inputs)

    continuation = sub.add_parser("continue-test-inputs",
                                  help="choose untried inputs for unverified priority cases")
    continuation.add_argument("domain", help="JSON field-to-values map path or - for stdin")
    continuation.add_argument("--priority-cases", required=True)
    continuation.add_argument("--observations", required=True,
                              help="JSON array of executed inputs and verified target indices")
    continuation.add_argument("--exclude", help="JSON array of field combinations to exclude")
    continuation.add_argument("--limit", type=int, default=1)
    continuation.add_argument("--max-combinations", type=int, default=4096)
    continuation.set_defaults(func=cmd_continue_test_inputs)

    fixture_feedback = sub.add_parser("fixture-feedback",
                                      help="derive execution feedback from paired value fixtures")
    fixture_feedback.add_argument("diff", help="unified diff path or - for stdin")
    fixture_feedback.add_argument("fixtures", help="patch-bound value fixture file")
    fixture_feedback.set_defaults(func=cmd_fixture_feedback)

    pair_inputs = sub.add_parser("plan-test-pairs", help="select matched inputs for two field variants")
    pair_inputs.add_argument("domain", help="JSON field-to-values map path or - for stdin")
    pair_inputs.add_argument("variants", help="JSON object with field, reference and candidate")
    pair_inputs.add_argument("--limit", type=int, default=3, help="maximum number of pairs")
    pair_inputs.add_argument("--max-combinations", type=int, default=4096)
    pair_inputs.add_argument("--isolate-values", help="JSON map of shared context values to isolate")
    pair_inputs.add_argument("--exclude", help="JSON array of field combinations to exclude")
    pair_inputs.add_argument("--priority-cases", help="JSON array of shared context combinations to try together")
    pair_inputs.add_argument("--pack-priority-cases", action="store_true",
                             help="combine compatible priority cases in shared contexts")
    pair_inputs.add_argument("--numeric-boundaries", help="JSON map of numeric shared-context cutoffs")
    pair_inputs.add_argument("--comparison-pairs", help="JSON array of numeric shared-context field pairs")
    pair_inputs.add_argument("--integer-boundary-ranges", help="JSON map of inclusive integer shared-context ranges")
    pair_inputs.add_argument("--allow-omission", action="store_true",
                             help="keep fields absent on the variant that does not specify them")
    pair_inputs.set_defaults(func=cmd_plan_test_pairs)

    rv = sub.add_parser("review-verify")
    rv.add_argument("--votes-json", dest="votes_json", required=True)
    rv.add_argument("--run-id", dest="run_id", type=int, default=None)
    rv.add_argument("--findings-json", dest="findings_json", default="")
    rv.set_defaults(func=cmd_review_verify)

    rro = sub.add_parser("review-run-open")
    rro.add_argument("--change-ref", dest="change_ref", required=True)
    rro.add_argument("--expected-lenses-json", default="")
    rro.add_argument("--expected-commands-json", default="")
    rro.add_argument("--expected-external-scans-json", default="")
    rro.add_argument("--repo", default="")
    rro.add_argument("--mode", default="regular", choices=["regular", "deep"])
    rro.add_argument("--host", default="")
    rro.add_argument("--model", default="")
    rro.add_argument("--skill-rev", dest="skill_rev", default="")
    rro.add_argument("--context-ref", dest="context_ref", default="")
    rro.set_defaults(func=cmd_review_run_open)

    rrc = sub.add_parser("review-run-close")
    rrc.add_argument("--run-id", dest="run_id", type=int, required=True)
    rrc.add_argument("--status", required=True, choices=["complete", "degraded"])
    rrc.add_argument("--evidence-json", dest="evidence_json", required=True)
    rrc.set_defaults(func=cmd_review_run_close)

    rrs = sub.add_parser("review-run-show")
    rrs.add_argument("--run-id", dest="run_id", type=int, required=True)
    rrs.set_defaults(func=cmd_review_run_show)

    fv = sub.add_parser("finding-verdict")
    fv.add_argument("--finding-id", dest="finding_id", type=int, required=True)
    fv.add_argument("--verdict", required=True,
                    choices=["accepted", "rejected", "modified"])
    fv.add_argument("--note", default="")
    fv.set_defaults(func=cmd_finding_verdict)

    rl = sub.add_parser("refute-lenses")
    rl.add_argument("--count", type=int, required=True)
    rl.set_defaults(func=cmd_refute_lenses)

    rvl = sub.add_parser("review-lenses")
    rvl.add_argument("--repo", required=True)
    rvl.add_argument("--paths", nargs="*", default=[])
    rvl.add_argument("--labels", nargs="*", default=[])
    rvl.add_argument("--ratchet-top", dest="ratchet_top", type=int, default=0,
                     help="append N ratchet probes (deep mode); 0 = regular (base only)")
    rvl.add_argument("--ratchet-domain-pack", dest="ratchet_domain_pack", default=None)
    rvl.set_defaults(func=cmd_review_lenses)

    rtl = sub.add_parser("ratchet-lenses")
    rtl.add_argument("--domain-pack", dest="domain_pack", default=None,
                     help="filter escapes by domain_pack (default: all)")
    rtl.add_argument("--max-lenses", dest="max_lenses", type=int, default=8)
    rtl.add_argument("--samples", type=int, default=3,
                     help="precedent descriptions embedded per lens")
    rtl.set_defaults(func=cmd_ratchet_lenses)

    ss = sub.add_parser("spec-source")
    ss.add_argument("--ref", required=True)
    ss.set_defaults(func=cmd_spec_source)

    sr = sub.add_parser("spec-requirements")
    sr.add_argument("--ref", required=True)
    sr.add_argument("--spec-root", dest="spec_root", required=True,
                    help="path to the cowboy repo root containing docs/{cips,whitepaper}")
    sr.set_defaults(func=cmd_spec_requirements)

    cf = sub.add_parser("conformance")
    cf.add_argument("--spec-root", dest="spec_root", default=None,
                    help="path to the cowboy repo root; enables CIP gap/percent reporting")
    cf.set_defaults(func=cmd_conformance)

    ro = sub.add_parser("ratchet-open")
    ro.add_argument("--escape-id", dest="escape_id", required=True)
    ro.add_argument("--desc", required=True)
    ro.add_argument("--root-cause", dest="root_cause", default="")
    ro.add_argument("--change-ref", dest="change_ref", default=None)
    ro.add_argument("--missed-by-run", dest="missed_by_run", type=int, default=None,
                    help="review_run id that reviewed this change but missed the bug")
    ro.set_defaults(func=cmd_ratchet_open)

    rc = sub.add_parser("ratchet-close")
    rc.add_argument("--escape-id", dest="escape_id", required=True)
    rc.add_argument("--spawned-check", dest="spawned_check", default="")
    rc.add_argument("--inv-json", dest="inv_json", required=True)
    rc.add_argument("--fix-ref", dest="fix_ref", default=None,
                    help="commit that fixed the escaped bug")
    rc.set_defaults(func=cmd_ratchet_close)

    gr = sub.add_parser("gate-record")
    gr.add_argument("--change-ref", dest="change_ref", required=True)
    gr.add_argument("--verdict", required=True,
                    choices=["pass", "block", "escalate"])
    gr.add_argument("--evidence-json", dest="evidence_json", default="[]")
    gr.set_defaults(func=cmd_gate_record)

    mt = sub.add_parser("metrics")
    mt.set_defaults(func=cmd_metrics)

    ri = sub.add_parser("reconcile-invariants",
                        help="seed catalog invariants the DB registry is missing "
                             "(dry-run unless --apply); reports per-repo coverage gaps")
    ri.add_argument("--apply", action="store_true",
                    help="write the missing invariants (default: dry-run report only)")
    ri.add_argument("--verify", action="store_true",
                    help="run each candidate's anchor test first; seed only the green ones")
    ri.add_argument("--workspace", default="/home/ubuntu/workspace",
                    help="root holding the per-repo checkouts (used by --verify)")
    ri.add_argument("--repo-root", action="append", default=[],
                    help="override a repo's checkout path: repo=/abs/path (repeatable)")
    ri.add_argument("--domain-pack", dest="domain_pack", default="cowboy")
    ri.set_defaults(func=cmd_reconcile_invariants)

    wd = sub.add_parser("worktree-diff")
    wd.add_argument("--repo-root", default=".")
    wd.add_argument("--base")
    wd.set_defaults(func=cmd_worktree_diff)

    st = sub.add_parser("setup")
    st.add_argument("--host", action="append", choices=tuple(_SKILL_HOSTS),
                    help="install only this host (repeatable); default: claude and codex")
    st.set_defaults(func=cmd_setup)

    oe = sub.add_parser("onboard-estimate")
    oe.add_argument("--repo", required=True)
    oe.set_defaults(func=cmd_onboard_estimate)

    od = sub.add_parser("onboard-detect")
    od.add_argument("--repo", required=True)
    od.set_defaults(func=cmd_onboard_detect)

    orp = sub.add_parser("onboard-report")
    # 必填, 无默认: derive_db 是 overwrite-style, 默认 "cowboy" 会清零已策展的 pack(见 conftest 事故记录)
    orp.add_argument("--domain-pack", required=True)
    orp.add_argument("--concepts-dir", required=True)
    orp.add_argument("--repo-root", action="append", default=[])
    orp.set_defaults(func=cmd_onboard_report)

    pc = sub.add_parser("plan-cost")
    pc.add_argument("--domain-pack", default="cowboy")
    pc.add_argument("--concepts-dir", required=True)
    pc.add_argument("--repo-root", action="append", default=[])
    pc.add_argument("--touches", required=True, help="JSON file: [{concept_id, op, importance?, est_scope?}]")
    pc.set_defaults(func=cmd_plan_cost)

    for name, fn in (("concept-tree", cmd_concept_tree), ("concept-list", cmd_concept_list)):
        cp = sub.add_parser(name)
        cp.add_argument("--domain-pack", default="cowboy")
        cp.add_argument("--concepts-dir", required=True)
        cp.add_argument("--repo-root", action="append", default=[],
                        help="repo=abs_path (可多次); anchor 校验用")
        cp.set_defaults(func=fn)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Exception as e:  # 边界:把任何确定性失败转成 degraded 信号给 skill
        return _fail(f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    sys.exit(main())
