"""Shared rendering for dependency evidence and bounded review planning."""

from dataclasses import dataclass
import json
from typing import TYPE_CHECKING

from marshal_core.review_patch_locations import patch_file_paths, patch_locations

if TYPE_CHECKING:
    from marshal_core.review_api import ReviewSourceExcerpt, VersionedImportCandidate


def package_constructor_guidance(rows):
    return (
        "Integrity-verified npm archive facts for changed consumers. With successful built-in Node.js "
        "require of the selected ESM entry, it returns a namespace object. The default is absent and "
        "there is no module.exports interoperability export. If a caller reaches the listed "
        "nullish-default fallback and constructor, verify its base behavior and user-visible impact.\n"
        + json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    )


def dependency_evidence_for_patch(candidates, sources, patch, full_locations):
    """Use a visible anchor line when available and otherwise use its file."""
    paths = patch_file_paths(patch)
    unit_locations = patch_locations(patch) if full_locations else {}

    def includes(path, line):
        return line not in full_locations.get(path, {}) or line in unit_locations.get(path, {})

    return (
        [row for row in candidates if row.anchor_path in paths and includes(row.anchor_path, row.line)],
        [source for source in sources
         if (not source.paths or paths.intersection(source.paths))
         and (source.anchor_line is None or includes(source.paths[0], source.anchor_line))],
    )


def dependency_evidence_groups(candidates, sources):
    """Keep each anchored candidate with its excerpts when checking input budgets."""
    anchors = {
        (source.paths[0], source.anchor_line) for source in sources if source.anchor_line is not None
    }
    groups = {}
    for row in candidates:
        path, line = row.anchor_path, row.line
        key = (path, line, row.dependency_repository) if (path, line) in anchors else (path, None, None)
        groups.setdefault(key, []).append(row)
    for (path, line, dependency), related in groups.items():
        local_paths = {row.config_path for row in related}
        local_paths.update(row.consumer.path for row in related if row.consumer is not None)
        yield related, [
            source for source in sources if path in source.paths
            and (source.anchor_line is None or source.anchor_line == line and (
                source.repository == dependency if source.role == "dependency" else source.path in local_paths
            ))
        ]


def dependency_excerpt_variants(candidates, sources):
    """Prefer raw excerpts and retain verified JS import facts when they do not fit."""
    yield sources, []
    if all(row.profile == "npm-node-esm" for row in candidates):
        omitted = [source for source in sources if source.role == "dependency"]
        if omitted:
            yield [source for source in sources if source.role != "dependency"], omitted


def dependency_compaction(candidates, omitted):
    first = candidates[0]
    return {
        "dependency": first.dependency_repository,
        "anchor_path": first.anchor_path,
        "line": first.line,
        "members": [row.member for row in candidates],
        "omitted_excerpts": [
            {"repository": row.repository, "revision": row.revision, "path": row.path,
             "start_line": row.start_line, "sha256": row.sha256}
            for row in omitted
        ],
    }


@dataclass(frozen=True)
class _DependencyEvidence:
    candidates: list["VersionedImportCandidate"]
    excerpts: list["ReviewSourceExcerpt"]
    omitted: list["ReviewSourceExcerpt"]


def _unique_excerpts(plan):
    excerpts = []
    for group in plan:
        excerpts.extend(excerpt for excerpt in group.excerpts if excerpt not in excerpts)
    return excerpts


def select_dependency_evidence(candidates, sources, evaluate, *, max_candidates=None):
    """Fit dependency evidence, reclaiming optional excerpts before omitting a candidate."""
    selected = []
    selected_candidates = []
    for rows, excerpts in dependency_evidence_groups(candidates, sources):
        trial_rows = [*selected_candidates, *rows]
        if max_candidates is not None and len(trial_rows) > max_candidates:
            continue
        options = [_DependencyEvidence(rows, snippets, omitted)
                   for snippets, omitted in dependency_excerpt_variants(rows, excerpts)]

        def choose(prefix):
            choice = None
            for option in options:
                rank = evaluate(trial_rows, _unique_excerpts([*prefix, option]))
                if rank is not None and (choice is None or rank > choice[1]):
                    choice = option, rank
                    if rank[0]:
                        break
            return choice

        prefix = selected.copy()
        choice = choose(prefix)
        if choice is None:
            reclaimable = []
            for index, group in enumerate(prefix):
                if not group.omitted:
                    snippets, omitted = list(dependency_excerpt_variants(group.candidates, group.excerpts))[-1]
                    if omitted:
                        reclaimable.append((index, _DependencyEvidence(group.candidates, snippets, omitted)))
            reclaimable.sort(key=lambda item: -sum(len(source.text) for source in item[1].omitted))
            for index, compact in reclaimable:
                prefix[index] = compact
                choice = choose(prefix)
                if choice is not None:
                    break
        if choice is None:
            continue
        option, rank = choice
        plan = [*prefix, option]
        for index, original in enumerate(selected):
            if plan[index] is original:
                continue
            restored = plan.copy()
            restored[index] = original
            restored_rank = evaluate(trial_rows, _unique_excerpts(restored))
            if restored_rank is not None and restored_rank >= rank:
                plan, rank = restored, restored_rank
        selected, selected_candidates = plan, trial_rows

    selected_sources = _unique_excerpts(selected)
    compactions = []
    for group in selected:
        omitted = [excerpt for excerpt in group.omitted if excerpt not in selected_sources]
        if omitted:
            compactions.append(dependency_compaction(group.candidates, omitted))
    return selected_candidates, selected_sources, compactions


def versioned_import_guidance(candidates):
    binding_details = ""
    failures = [row.export_binding_failure for row in candidates if row.export_binding_failure is not None]
    if any(failure.target_path is not None for failure in failures):
        binding_details = (
            " When export_binding_failure includes target_path, the re-export names a member absent from "
            "that resolved module. Otherwise it names an undeclared local binding. Both failures prevent "
            "module linking. The consumer's member identifies its import into that module."
        )
    elif failures:
        binding_details = (
            " When export_binding_failure is present, the module cannot link because the export clause "
            "names an undeclared local binding. The consumer's member identifies its import into that module."
        )
    path_details = (
        " When module_path_failure is present, the relative target is absent from the pinned Git tree. "
        "Verify what the published artifact contains before attributing the same failure to an installed package."
    ) if any(row.module_path_failure is not None for row in candidates) else ""
    import_details = (
        " When import_binding_failure is present, the internal static import names a member absent "
        "from the resolved ESM target. Linking fails even if the consumer's own import is declared."
    ) if any(row.import_binding_failure is not None for row in candidates) else ""
    ambiguity_details = (
        " When ambiguous_export is present, star exports resolve the name to distinct bindings. "
        "If reference_path is present, an internal named reference cannot link. Otherwise the "
        "evidence applies to consumers of the ambiguous name."
    ) if any(row.ambiguous_export is not None for row in candidates) else ""
    blocked_details = ""
    blocked = [row.blocked_package_export for row in candidates if row.blocked_package_export is not None]
    if any(row.reason != "null_target" for row in blocked):
        blocked_details = (
            " When blocked_package_export is present, the named subpath is unavailable before module loading. "
            "Reason unexported_subpath means no exact or pattern mapping matched. Reason unmatched_conditions "
            "means the selected mapping did not yield an entry under the checked conditions. "
            "Reason empty_target_array means the selected target list was empty. A missing reason "
            "indicates a null target."
        )
    elif blocked:
        blocked_details = (
            " When blocked_package_export is present, the selected null target blocks the named package "
            "subpath before module loading. Later fallback conditions do not apply."
        )
    return (
        "Pinned dependency import candidates. A required import is available in the prior "
        "dependency pin or another build profile and unavailable in the affected version. "
        "Confirm the import boundary and its operational impact. When present_members are listed, "
        "the affected version declares those names in the same module. Attribute a missing export "
        "only to the member shown as absent."
        + binding_details + path_details + import_details + ambiguity_details + blocked_details + "\n"
        + json.dumps([item.model_dump() for item in candidates])
    )


def source_excerpt_guidance(source):
    location = f"{source.repository}@{source.revision}/{source.path}:{source.start_line}"
    return f"Pinned {source.role} source {location}\n{source.text}"


def dependency_context(candidates, sources):
    blocks = [versioned_import_guidance(candidates)] if candidates else []
    blocks.extend(source_excerpt_guidance(source) for source in sources)
    return "\n\n".join(blocks)


def npm_lock_constraints_for_patch(checks, patch):
    locations = patch_locations(patch)
    facts = {}
    for check in checks:
        constraint = check.get("npm_lock_constraint")
        if constraint is None:
            continue
        path = constraint.get("anchor_path", constraint["lockfile"])
        line = constraint.get("anchor_line", constraint["line"])
        if locations.get(path, {}).get(line) == "changed_line":
            row = {"dependency": check["dependency"], **constraint}
            facts[tuple(row.values())] = row
    return sorted(facts.values(), key=lambda row: (row["satisfies"], row["lockfile"], row["line"], row["manifest_path"]))


def npm_lock_constraint_guidance(rows):
    stale_note = (
        " The recorded lock importer declaration may differ from the manifest while npm ci still accepts the "
        "selected version. Assess range compatibility from satisfies, and cite the installed version when reporting "
        "a mismatch. The lockfile line identifies the installed version entry."
    ) if any("lock_importer_declaration" in row for row in rows) else ""
    return (
        "Pinned npm dependency range checks from the head manifest and lockfile. "
        "Use the recorded declaration and satisfies result when evaluating a direct dependency range mismatch. "
        "These checks cover only the listed installed entry and declaration. "
        "Installation, runtime exports, and other dependency constraints require their own evidence."
        + stale_note + "\n"
        + json.dumps(rows)
    )


def npm_lock_constraint_variants(rows):
    while rows:
        yield rows
        rows = rows[:len(rows) // 2]
