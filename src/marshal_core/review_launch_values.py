"""Check Helm-required flag values against pinned Go duration declarations."""

import json
import re
from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field, model_validator

from marshal_core.review_api import LaunchCompatibilityCandidate, LaunchValueRequirement, ReviewSourceExcerpt, _validate_paths
from marshal_core.review_launch_context import _FLAG, _GO_TOKEN
from marshal_core.review_patch_locations import patch_file_paths

_STRING = r'"(?:\\.|[^"\\])*"'
_ACTION = re.compile(r"\{\{-?\s*((?:`[^`]*`|" + _STRING + r'|[^}"`]|}(?!}))*?)\s*-?\}\}', re.S)
_BINDING = re.compile(r'(\$\w+)\s*:=\s*default\s+""\s+\(index\s+\$\w+\s+(' + _STRING + r')\)\s*\|\s*toString\Z')
_ASSIGNMENT = re.compile(r"(\$\w+)\s*:?=")
_REQUIREMENT = re.compile(r"if\s+ne\s+(\$\w+)\s+(" + _STRING + r")\Z")
_UNITLESS = re.compile(r"[+-]?[0-9]+\Z")


class HelmDurationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    template_path: str
    consumer_path: str
    consumer_repository: str = Field(pattern=r"^\S+$")
    consumer_revision: str = Field(pattern=r"^\S+$")
    flagset: str = Field(default="fs", pattern=r"^[A-Za-z_]\w*$")

    @model_validator(mode="after")
    def validate_paths(self):
        _validate_paths([self.template_path])
        _validate_paths([self.consumer_path])
        return self


def _helm_requirements(text):
    actions = [(match[1].strip(), text.count("\n", 0, match.start()) + 1)
               for match in _ACTION.finditer(text) if not match[1].lstrip().startswith("/*")]
    scopes = [{}]
    for index, (statement, line) in enumerate(actions):
        if match := _BINDING.fullmatch(statement):
            try:
                scopes[-1][match[1]] = json.loads(match[2])
            except ValueError:
                scopes[-1][match[1]] = None
        elif match := _ASSIGNMENT.match(statement):
            for values in reversed(scopes):
                if match[1] in values:
                    values[match[1]] = None
                    break
        if (match := _REQUIREMENT.fullmatch(statement)) and index + 1 < len(actions):
            following = actions[index + 1][0]
            if following.startswith("fail "):
                flag = next((scope[match[1]] for scope in reversed(scopes) if match[1] in scope), None)
                if flag is not None and _FLAG.fullmatch(f"--{flag}"):
                    try:
                        yield f"--{flag}", json.loads(match[2]), line
                    except ValueError:
                        pass
        keyword = statement.split(maxsplit=1)[0] if statement else ""
        if keyword in {"if", "with", "range", "define", "block"}:
            scopes.append({})
        elif keyword == "end" and len(scopes) > 1:
            scopes.pop()
        elif keyword == "else" and len(scopes) > 1:
            scopes[-1] = {}


def _duration_flags(text, receiver):
    tokens = [token for token in _GO_TOKEN.finditer(text) if not token.group().startswith(("//", "/*"))]
    words = [token.group() for token in tokens]
    prefix = [receiver, ".", "DurationVar", "("]
    for index in range(len(words) - len(prefix)):
        if words[index:index + len(prefix)] != prefix:
            continue
        start = index + len(prefix)
        callee = words[start:start + 5]
        # The first argument is an address of a simple receiver field.
        if len(callee) != 5 or callee[0] != "&" or callee[2] != "." or callee[4] != ",":
            continue
        name_index = start + len(callee)
        if name_index + 1 >= len(words) or words[name_index + 1] != ",":
            continue
        try:
            flag = "--" + json.loads(words[name_index])
        except (ValueError, TypeError):
            continue
        if _FLAG.fullmatch(flag):
            yield flag, text.count("\n", 0, tokens[name_index].start()) + 1


def discover_helm_duration_conflicts(patch, repository, base, head, spec, *, read, resolve):
    path = spec.template_path
    if path not in patch_file_paths(patch):
        raise ValueError("the Helm template must be a file in the patch")
    old, new = [read(repository, rev, path) for rev in (base, head)]
    consumer = resolve(spec.consumer_repository, spec.consumer_revision)
    code = read(spec.consumer_repository, consumer, spec.consumer_path)
    durations = dict(_duration_flags(code, spec.flagset))
    previous = {(flag, value) for flag, value, _ in _helm_requirements(old)}
    findings, excerpts = {}, {}

    def excerpt(repo, revision, file, source, line, role):
        start = max(0, line - 5)
        text = "".join(source.splitlines(keepends=True)[start:line + 9])
        excerpts[repo, revision, file, start] = ReviewSourceExcerpt(
            repository=repo, revision=revision, role=role, path=file, start_line=start + 1,
            text=text, sha256=sha256(text.encode()).hexdigest(), paths=[path],
        )

    for flag, value, line in _helm_requirements(new):
        if (flag not in durations or (flag, value) in previous or not _UNITLESS.fullmatch(value)
                or not value.lstrip("+-0")):
            continue
        findings[flag, value, line] = LaunchCompatibilityCandidate(
            flag=flag, anchor_path=path, caller_repository=repository, caller_revision=head,
            caller_path=path, line=line, value_requirement=LaunchValueRequirement(
                value=value, consumer_repository=spec.consumer_repository, consumer_revision=consumer,
                consumer_path=spec.consumer_path, consumer_line=durations[flag], reason="go_duration_requires_units",
            ),
        )
        excerpt(repository, head, path, new, line, "head")
        role = "dependency" if spec.consumer_repository != repository else "head" if consumer == head else "history"
        excerpt(spec.consumer_repository, consumer, spec.consumer_path, code, durations[flag], role)
    return list(findings.values()), list(excerpts.values())
