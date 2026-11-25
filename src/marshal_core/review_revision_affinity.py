"""Identify reads that pair a repository with another repository's revision."""

import ast
from functools import lru_cache
from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field, model_validator

from marshal_core.review_api import ReviewSourceExcerpt, RevisionAffinityCandidate, _validate_paths
from marshal_core.review_patch_locations import patch_locations


class RevisionAffinityRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    loader: str = Field(min_length=1)
    repository_parameter: str = Field(pattern=r"^\w+$")
    repository_position: int | None = Field(default=0, ge=0)
    revision_parameter: str = Field(default="revision", pattern=r"^\w+$")
    revision_position: int | None = Field(default=None, ge=0)
    revisions_by_repository: dict[str, str] = Field(min_length=2)

    @model_validator(mode="after")
    def validate_rule(self):
        _validate_paths([self.path])
        for expression in [self.loader, *self.revisions_by_repository, *self.revisions_by_repository.values()]:
            try:
                node = ast.parse(expression, mode="eval").body
            except SyntaxError as error:
                raise ValueError("revision affinity selectors need a Python name or attribute") from error
            if _selector(node) != expression:
                raise ValueError("revision affinity selectors need a dotted Python name")
        if (self.repository_parameter == self.revision_parameter
                or (self.repository_position is not None and self.repository_position == self.revision_position)):
            raise ValueError("repository and revision selectors need different arguments")
        if len(set(self.revisions_by_repository.values())) != len(self.revisions_by_repository):
            raise ValueError("each revision affinity entry needs a distinct revision selector")
        return self


class RevisionAffinitySpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    rules: list[RevisionAffinityRule] = Field(min_length=1, max_length=100)


def _selector(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (prefix := _selector(node.value)):
        return f"{prefix}.{node.attr}"
    return None


def _argument(call, name, position):
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword
    if position is None or len(call.args) <= position:
        return None
    if any(isinstance(arg, ast.Starred) for arg in call.args[:position + 1]):
        return None
    return call.args[position]


def _calls(tree, rule):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _selector(node.func) != rule.loader:
            continue
        repo_arg = _argument(node, rule.repository_parameter, rule.repository_position)
        ref_arg = _argument(node, rule.revision_parameter, rule.revision_position)
        repo = _selector(repo_arg.value if isinstance(repo_arg, ast.keyword) else repo_arg)
        ref = _selector(ref_arg.value if isinstance(ref_arg, ast.keyword) else ref_arg)
        if repo in rule.revisions_by_repository and ref is not None:
            yield node, repo_arg, ref_arg, repo, ref


def discover_revision_affinity(patch, repository, base, head, spec, *, tracked, read):
    """Connect a changed reference argument to the declared owner of that reference."""
    candidates, excerpts = [], {}
    locations = patch_locations(patch)
    relevant = [rule for rule in spec.rules if locations.get(rule.path)]
    if not relevant:
        return candidates, []
    base_paths, head_paths = set(tracked(repository, base)), set(tracked(repository, head))

    @lru_cache
    def source(revision, path):
        code = read(repository, revision, path)
        try:
            return ast.parse(code), code.splitlines(keepends=True)
        except SyntaxError:
            return ast.Module(body=[], type_ignores=[]), []

    seen = set()
    for rule in relevant:
        if rule.path not in head_paths:
            continue
        previous = _calls(source(base, rule.path)[0], rule) if rule.path in base_paths else ()
        tree, after = source(head, rule.path)
        old_calls = {ast.dump(node) for node, _, _, _, _ in previous}
        owners = {revision: repo for repo, revision in rule.revisions_by_repository.items()}
        for node, repo_arg, ref_arg, repo, ref in _calls(tree, rule):
            expected = rule.revisions_by_repository[repo]
            if ref == expected or ref not in owners or ast.dump(node) in old_calls:
                continue
            lines = locations[rule.path]
            anchors = (ref_arg.lineno, repo_arg.lineno, node.lineno)
            line = next((number for number in anchors if lines.get(number) == "changed_line"), None)
            key = rule.path, line, node.col_offset, rule.loader
            if line is None or key in seen:
                continue
            seen.add(key)
            candidates.append(RevisionAffinityCandidate(
                anchor_path=rule.path, line=line, loader=rule.loader, repository_expression=repo,
                revision_expression=ref, revision_owner=owners[ref], expected_revision=expected,
            ))
            start = max(1, min(line, node.lineno) - 1)
            end = max(line, node.end_lineno)
            snippet = "".join(after[start - 1:end])
            excerpts[rule.path, start, end] = ReviewSourceExcerpt(
                repository=repository, revision=head, role="head", path=rule.path, start_line=start,
                text=snippet, sha256=sha256(snippet.encode()).hexdigest(), paths=[rule.path],
            )
    return sorted(candidates, key=lambda item: (item.anchor_path, item.line, item.loader)), list(excerpts.values())
