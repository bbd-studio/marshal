"""Assemble portable review evidence from local Git history and paired fixtures."""

from hashlib import sha256
import os
from pathlib import Path
import subprocess
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from marshal_core.review_api import ReviewEvidenceBundle, ReviewSourceExcerpt, _validate_paths
from marshal_core.review_call_context import CallCompatibilitySpec, discover_call_compatibility
from marshal_core.review_dependency_profiles import (
    DependencyImportSpec, RequirementImportSpec, discover_dependency_imports, discover_requirement_imports,
)
from marshal_core.review_import_context import (
    ImportRemovalSpec, ImportTraceSpec, discover_import_context, discover_removed_imports,
)
from marshal_core.review_import_exports import discover_removed_exports
from marshal_core.review_launch_context import LaunchCompatibilitySpec, discover_removed_flags
from marshal_core.review_launch_values import HelmDurationSpec, discover_helm_duration_conflicts
from marshal_core.review_native_imports import NativeImportSpec, discover_native_imports
from marshal_core.review_output_contracts import OutputWriteSpec, discover_output_writes
from marshal_core.review_revision_affinity import RevisionAffinitySpec, discover_revision_affinity
from marshal_core.review_value_fixtures import ValueFixtureSet, build_value_fixture_evidence


class SourceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    repository: str = Field(pattern=r"^\S+$")
    role: Literal["base", "head", "dependency"]
    revision: str | None = Field(default=None, pattern=r"^\S+$")
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    paths: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_selection(self):
        _validate_paths([self.path])
        _validate_paths(self.paths)
        if self.end_line < self.start_line:
            raise ValueError("source excerpt end must follow its start")
        if (self.role == "dependency") != (self.revision is not None):
            raise ValueError("only dependency excerpts require an independent revision")
        return self


class ReviewEvidenceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    repository: str = Field(pattern=r"^\S+$")
    base_revision: str = Field(pattern=r"^\S+$")
    head_revision: str = Field(pattern=r"^\S+$")
    checkouts: dict[str, str]
    sources: list[SourceSelection] = Field(default_factory=list)
    import_trace: ImportTraceSpec | None = None
    import_removals: ImportRemovalSpec | None = None
    call_compatibility: CallCompatibilitySpec | None = None
    launch_compatibility: LaunchCompatibilitySpec | None = None
    helm_duration_compatibility: HelmDurationSpec | None = None
    native_import_compatibility: NativeImportSpec | None = None
    dependency_import_compatibility: DependencyImportSpec | None = None
    requirement_import_compatibility: RequirementImportSpec | None = None
    readonly_output_compatibility: OutputWriteSpec | None = None
    revision_affinity: RevisionAffinitySpec | None = None


def _git(checkout: Path, *args: str, allow_no_match: bool = False) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), *args],
            check=True, capture_output=True, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )
    except subprocess.CalledProcessError as error:
        if allow_no_match and error.returncode == 1:
            return ""
        if b"lazy fetching disabled" in error.stderr:
            raise ValueError(f"pinned Git source objects are missing in {checkout}") from error
        raise ValueError(f"cannot read {args[0]} from local checkout {checkout}") from error
    return result.stdout.decode()


def prepare_review_evidence(
    patch: str, manifest: ReviewEvidenceManifest, *, fixtures: ValueFixtureSet | None = None,
    directory: Path = Path("."),
) -> ReviewEvidenceBundle:
    """Capture tracked source at fixed commits and combine it with observed test outcomes."""
    commits = {}

    def checkout(repository):
        if repository not in manifest.checkouts:
            raise ValueError(f"no local checkout declared for {repository}")
        return directory / manifest.checkouts[repository]

    def commit(repository, revision):
        key = repository, revision
        if key not in commits:
            commits[key] = _git(checkout(repository), "rev-parse", "--verify", "--end-of-options",
                                f"{revision}^{{commit}}").strip()
        return commits[key]

    pair = {
        "base": commit(manifest.repository, manifest.base_revision),
        "head": commit(manifest.repository, manifest.head_revision),
    }
    sources = []
    for request in manifest.sources:
        if request.role != "dependency" and request.repository != manifest.repository:
            raise ValueError("base and head excerpts must belong to the patch repository")
        revision = (commit(request.repository, request.revision) if request.role == "dependency"
                    else pair[request.role])
        lines = _git(checkout(request.repository), "show", f"{revision}:{request.path}").splitlines(keepends=True)
        if request.end_line > len(lines):
            raise ValueError(f"source excerpt exceeds the length of {request.path}")
        text = "".join(lines[request.start_line - 1:request.end_line])
        sources.append(ReviewSourceExcerpt(
            repository=request.repository, revision=revision, role=request.role, path=request.path,
            start_line=request.start_line, text=text, sha256=sha256(text.encode()).hexdigest(), paths=request.paths,
        ))
    def dependencies(revisions):
        if manifest.repository in revisions:
            raise ValueError("the patch repository is already included in import analysis")
        return {repo: commit(repo, ref) for repo, ref in revisions.items()}

    def tracked(repo, revision):
        return _git(checkout(repo), "ls-tree", "-r", "--name-only", "-z", revision).split("\0")

    def read(repo, revision, source_path):
        return _git(checkout(repo), "show", f"{revision}:{source_path}")

    def search(repo, revision, terms):
        patterns = [arg for term in terms for arg in ("-e", term)]
        matches = _git(checkout(repo), "grep", "-l", "-z", "-F", *patterns, revision, "--", "*.py",
                       allow_no_match=True)
        return [match.removeprefix(f"{revision}:") for match in matches.split("\0") if match]

    if (spec := manifest.import_trace) is not None:
        sources.extend(discover_import_context(
            patch, manifest.repository, pair["head"], dependencies(spec.dependency_revisions), spec,
            tracked=tracked, read=read, search=search,
        ))

    removed_imports = None
    if (removal := manifest.import_removals) is not None:
        def history(module):
            root = module.replace(".", "/")
            paths = [
                f"{prefix}{root}{suffix}"
                for prefix in ("", "src/", "python/") for suffix in (".py", "/__init__.py")
            ]
            rows = _git(
                checkout(manifest.repository), "log", "-1", "--first-parent", "--no-renames",
                "--diff-filter=D", "--format=%H", "--name-only", pair["base"], "--", *paths,
            ).split()
            if len(rows) == 2:
                deletion, source_path = rows
                return commit(manifest.repository, f"{deletion}^"), source_path
            return None

        pinned = dependencies(removal.dependency_revisions)
        removed_imports, excerpts = discover_removed_imports(
            patch, manifest.repository, pair["base"], pair["head"], pinned,
            removal, tracked=tracked, read=read, search=search, history=history,
        )
        sources.extend(excerpts)
        remaining = removal.max_candidates - len(removed_imports)
        if removal.include_exports and remaining:
            members, excerpts = discover_removed_exports(
                patch, manifest.repository, pair["base"], pair["head"], pinned,
                removal.model_copy(update={"max_candidates": remaining}), tracked=tracked, read=read, search=search,
            )
            removed_imports.extend(members)
            sources.extend(excerpts)

    call_candidates = None
    if (calls := manifest.call_compatibility) is not None:
        call_candidates, excerpts = discover_call_compatibility(
            patch, manifest.repository, pair["base"], pair["head"], dependencies(calls.dependency_revisions),
            calls, tracked=tracked, read=read, search=search,
        )
        sources.extend(excerpts)

    launch_candidates = None
    if (launch := manifest.launch_compatibility) is not None:
        launch_candidates, excerpts = discover_removed_flags(
            patch, manifest.repository, pair["base"], pair["head"], launch, read=read, resolve=commit,
        )
        sources.extend(excerpts)

    if (duration := manifest.helm_duration_compatibility) is not None:
        conflicts, excerpts = discover_helm_duration_conflicts(
            patch, manifest.repository, pair["base"], pair["head"], duration, read=read, resolve=commit,
        )
        launch_candidates = [*(launch_candidates or ()), *conflicts]
        sources.extend(excerpts)

    native_imports = None
    if (native := manifest.native_import_compatibility) is not None:
        native_imports, excerpts = discover_native_imports(
            patch, manifest.repository, pair["base"], pair["head"], dependencies(native.dependency_revisions),
            native, tracked=tracked, read=read, search=search,
        )
        sources.extend(excerpts)

    versioned_imports = None
    if (profiles := manifest.dependency_import_compatibility) is not None:
        versioned_imports, excerpts = discover_dependency_imports(
            patch, manifest.repository, pair["base"], pair["head"], profiles,
            tracked=tracked, read=read, resolve=commit,
        )
        sources.extend(excerpts)

    if (requirements := manifest.requirement_import_compatibility) is not None:
        rows, excerpts = discover_requirement_imports(
            patch, manifest.repository, pair["base"], pair["head"], requirements,
            tracked=tracked, read=read, resolve=commit,
        )
        versioned_imports = [*(versioned_imports or ()), *rows]
        sources.extend(excerpts)

    output_writes = None
    if (readonly := manifest.readonly_output_compatibility) is not None:
        output_writes, excerpts = discover_output_writes(
            patch, manifest.repository, pair["base"], pair["head"], readonly,
            tracked=tracked, read=read, resolve=commit,
        )
        sources.extend(excerpts)

    revision_affinity = None
    if (affinity := manifest.revision_affinity) is not None:
        revision_affinity, excerpts = discover_revision_affinity(
            patch, manifest.repository, pair["base"], pair["head"], affinity, tracked=tracked, read=read,
        )
        sources.extend(excerpts)

    checks, observations = [], []
    if fixtures is not None:
        if (fixtures.base_revision, fixtures.head_revision) != (pair["base"], pair["head"]):
            raise ValueError("fixture revisions must match the pinned patch commits")
        evidence, observed = build_value_fixture_evidence(patch, fixtures)
        checks = evidence.checks
        if observed is not None:
            observations = observed.observations
    return ReviewEvidenceBundle(
        repository=manifest.repository, patch_sha256=sha256(patch.encode()).hexdigest(),
        base_revision=pair["base"], head_revision=pair["head"], sources=sources,
        observations=observations, checks=checks, removed_imports=removed_imports, call_candidates=call_candidates,
        launch_candidates=launch_candidates, native_imports=native_imports, versioned_imports=versioned_imports,
        output_writes=output_writes, revision_affinity=revision_affinity,
    )
