"""Check pinned launch arguments against an argparse option registry."""

import ast
from hashlib import sha256
import re
import shlex
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
import yaml

from marshal_core.review_api import LaunchCompatibilityCandidate, ReviewSourceExcerpt, _validate_paths
from marshal_core.review_patch_locations import patch_file_paths
from marshal_core.review_python_boundaries import _find_function, _nodes, _parse

_FLAG = re.compile(r"--[\w][\w.-]*\Z", re.ASCII)
_GO_TOKEN = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|`[^`]*`|\'(?:\\.|[^\'\\])*\'|[A-Za-z_]\w*|[^\s]', re.S)


class LauncherSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    repository: str = Field(pattern=r"^\S+$")
    revision: str | None = None
    path: str
    format: Literal["shell", "yaml", "go_append"]
    command: list[str] = Field(default_factory=list)
    argv_variable: str | None = Field(default=None, pattern=r"^[A-Za-z_]\w*$")

    @model_validator(mode="after")
    def validate_launcher(self):
        _validate_paths([self.path])
        if self.format == "go_append":
            if self.argv_variable is None or self.command:
                raise ValueError("Go launchers require an argv variable")
        elif not self.command or self.argv_variable is not None:
            raise ValueError("shell and YAML launchers require a command prefix")
        return self


class LaunchCompatibilitySpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    registry_path: str
    registry_function: str
    parser_parameter: str = Field(default="parser", pattern=r"^[A-Za-z_]\w*$")
    launchers: list[LauncherSpec] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def validate_registry(self):
        _validate_paths([self.registry_path])
        return self


def _registrations(source, function, parameter):
    owner = _find_function(_parse(source), function)
    if parameter not in {arg.arg for arg in owner.args.args + owner.args.posonlyargs + owner.args.kwonlyargs}:
        raise ValueError(f"argument registry must expose parser parameter {parameter}")
    receivers = {parameter}
    flags = {}
    for node in _nodes(owner.body):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if (isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute)
                    and isinstance(node.value.func.value, ast.Name) and node.value.func.value.id in receivers
                    and node.value.func.attr in {"add_argument_group", "add_mutually_exclusive_group"}):
                receivers.add(name)
            else:
                receivers.discard(name)
        if (not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute)
                or not isinstance(node.func.value, ast.Name) or node.func.value.id not in receivers
                or node.func.attr != "add_argument"):
            continue
        boolean = any(item.arg == "action" and ast.unparse(item.value).split(".")[-1] == "BooleanOptionalAction"
                      for item in node.keywords)
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _FLAG.fullmatch(arg.value):
                flags[arg.value] = arg.lineno
                if boolean:
                    flags["--no-" + arg.value[2:]] = arg.lineno
    return flags


def _options(args, prefix):
    if args[:len(prefix)] != prefix:
        return
    for value in args[len(prefix):]:
        if value == "--":
            break
        option = value.split("=", 1)[0]
        if _FLAG.fullmatch(option):
            yield option


def _shell(source, prefix):
    text = ""
    start = 1
    for line, raw in enumerate(source.splitlines(), 1):
        if not text:
            start = line
        if raw.endswith("\\"):
            text += raw[:-1] + " "
            continue
        try:
            lexer = shlex.shlex(text + raw, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            args = list(lexer)
        except ValueError:
            args = []
        text = ""
        if args[:1] == ["exec"]:
            args = args[1:]
        if any(token and not token.strip(";&|()<>") for token in args):
            continue
        for option in _options(args, prefix):
            yield option, start


def _yaml(source, prefix):
    visited = set()

    def visit(node):
        if id(node) in visited:
            return
        visited.add(id(node))
        if isinstance(node, yaml.nodes.MappingNode):
            fields = {key.value: value for key, value in node.value if isinstance(key, yaml.nodes.ScalarNode)}
            args = []
            for key in ("command", "args"):
                value = fields.get(key)
                if not isinstance(value, yaml.nodes.SequenceNode) or not all(
                    isinstance(child, yaml.nodes.ScalarNode) and child.tag == "tag:yaml.org,2002:str"
                    for child in value.value
                ):
                    break
                args.extend(child.value for child in value.value)
            else:
                for option in _options(args, prefix):
                    yield option, fields["args"].start_mark.line + 1
            for _, value in node.value:
                yield from visit(value)
        elif isinstance(node, yaml.nodes.SequenceNode):
            for child in node.value:
                yield from visit(child)

    try:
        documents = list(yaml.compose_all(source, Loader=yaml.SafeLoader))
    except yaml.YAMLError:
        return
    for document in documents:
        yield from visit(document)


def _go_append(source, variable):
    tokens = [token for token in _GO_TOKEN.finditer(source) if not token.group().startswith(("//", "/*"))]
    words = [token.group() for token in tokens]
    start = [variable, "=", "append", "(", variable, ","]
    for index in range(len(words) - len(start)):
        if words[index:index + len(start)] != start:
            continue
        begin = index + len(start)
        depth = 0
        for end in range(begin, len(words)):
            token = words[end]
            if depth == 0 and token in {",", ")"}:
                if end == begin + 1 and words[begin].startswith(('"', '`')):
                    value = words[begin][1:-1]
                    if value == "--":
                        break
                    option = value.split("=", 1)[0]
                    if _FLAG.fullmatch(option):
                        yield option, source.count("\n", 0, tokens[begin].start()) + 1
                begin = end + 1
                if token == ")":
                    break
            elif token in {"(", "[", "{"}:
                depth += 1
            elif token in {")", "]", "}"}:
                depth -= 1


def discover_removed_flags(patch, repository, base, head, spec, *, read, resolve):
    """Collect pinned launcher references and the removed argument registration."""
    path = spec.registry_path
    if path not in patch_file_paths(patch):
        raise ValueError("the argument registry must be a file in the patch")
    before, after = [read(repository, revision, path) for revision in (base, head)]
    old_flags, new_flags = [_registrations(source, spec.registry_function, spec.parser_parameter)
                            for source in (before, after)]
    removed = {flag for flag in old_flags if not any(new.startswith(flag) for new in new_flags)}
    findings, excerpts = {}, {}

    def add(repo, revision, role, file, source, line):
        start = max(0, line - 4)
        text = "".join(source.splitlines(keepends=True)[start:line + 5])
        excerpts[repo, revision, file, start] = ReviewSourceExcerpt(
            repository=repo, revision=revision, role=role, path=file, start_line=start + 1,
            text=text, sha256=sha256(text.encode()).hexdigest(), paths=[path],
        )

    for launcher in spec.launchers:
        repo = launcher.repository
        if launcher.revision is None and repo != repository:
            raise ValueError("a launcher in another repository requires a revision")
        revision = resolve(repo, launcher.revision) if launcher.revision else head
        role = "dependency" if repo != repository else "head" if revision == head else "history"
        source = read(repo, revision, launcher.path)
        if launcher.format == "go_append":
            options = _go_append(source, launcher.argv_variable)
        elif launcher.format == "yaml":
            options = _yaml(source, launcher.command)
        else:
            options = _shell(source, launcher.command)
        for flag, line in options:
            if flag not in removed:
                continue
            findings[repo, revision, launcher.path, flag, line] = LaunchCompatibilityCandidate(
                flag=flag, anchor_path=path, caller_repository=repo, caller_revision=revision,
                caller_path=launcher.path, line=line,
            )
            add(repository, base, "base", path, before, old_flags[flag])
            add(repo, revision, role, launcher.path, source, line)
    return list(findings.values()), list(excerpts.values())
