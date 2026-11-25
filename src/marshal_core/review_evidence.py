"""Assemble portable review evidence from local Git history and paired fixtures."""

from hashlib import sha256
import os
from pathlib import Path
import subprocess
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from marshal_core.review_api import ReviewEvidenceBundle, ReviewSourceExcerpt, _validate_paths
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


def _git(checkout: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), *args],
            check=True, capture_output=True, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )
    except subprocess.CalledProcessError as error:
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
        observations=observations, checks=checks,
    )
