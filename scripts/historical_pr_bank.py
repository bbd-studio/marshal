#!/usr/bin/env python3
"""Collect public historical fixes, freeze blind Git inputs, and score adjudications."""

import argparse
from collections import Counter
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryFile
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


QUERIES = {
    "memory": ('"memory leak"', '"unbounded memory"', '"out of memory"'),
    "crash": ('"server crash"', '"panic"', '"deadlock"'),
    "data_loss": ('"data loss"', '"data corruption"'),
    "security": ('"CVE" in:title', '"GHSA" in:title', '"security fix"'),
}
WEIGHT = {"critical": 3, "high": 2, "medium": 1}
CREDIT = {"hit": 1, "partial": 0.5, "miss": 0}
REPO_NAME = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+")
INTRODUCTION_LINE = re.compile(r"\b(?:introduc(?:ed|tion)|regression|caused by|relates to)\b", re.I)
LOCAL_PULL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)|(?<![\w/])#(\d+)")


def introduction_candidates(repo, number, body):
    """Keep local references near a regression claim for independent verification."""
    candidates = set()
    for line in (body or "").splitlines():
        if not INTRODUCTION_LINE.search(line):
            continue
        for match in LOCAL_PULL.finditer(line):
            linked_repo, linked_pull, short_pull = match.groups()
            if linked_repo and linked_repo.lower() != repo.lower():
                continue
            candidate = int(linked_pull or short_pull)
            if candidate != number:
                candidates.add(candidate)
    return sorted(candidates)


def github(path, **params):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "marshal-historical-pr-bank"}
    if token := os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"https://api.github.com/{path}?{urlencode(params)}", headers=headers)
    for attempt in range(3):
        try:
            with urlopen(request, timeout=25) as response:
                return json.load(response)
        except HTTPError as error:
            delay = error.headers.get("Retry-After")
            if attempt == 2 or error.code not in {403, 429, 502, 503, 504}:
                raise
            sleep(min(10, int(delay)) if delay and delay.isdigit() else 2 ** (attempt + 1))


def discover(repos, since, until, limit, categories):
    candidates = {}
    searches = []
    for repo in repos:
        if not REPO_NAME.fullmatch(repo):
            raise ValueError(f"invalid repository: {repo!r}")
        if github(f"repos/{repo}")["private"]:
            raise ValueError(f"repository must be public: {repo}")
        for category in categories:
            for term in QUERIES[category]:
                qualifiers = "" if " in:" in term else " in:title,body"
                query = f"repo:{repo} is:pr is:merged merged:{since}..{until} {term}{qualifiers}"
                response = github("search/issues", q=query, per_page=limit, sort="created", order="asc")
                searches.append({"query": query, "total": response["total_count"],
                                 "returned": len(response["items"]), "incomplete": response["incomplete_results"]})
                for item in response["items"]:
                    key = (repo, item["number"])
                    candidates.setdefault(key, set()).add(category)
    rows = []
    for (repo, number), categories in sorted(candidates.items()):
        pr = github(f"repos/{repo}/pulls/{number}")
        merged = pr["merged_at"]
        if not merged or not since <= date.fromisoformat(merged[:10]) <= until:
            continue
        # Changed-file count is a triage proxy. Reviewers grade the actual causal chain.
        files = pr["changed_files"]
        categories = sorted(categories)
        rows.append({
            "repository": repo, "number": number, "url": pr["html_url"], "title": pr["title"],
            "merged_at": merged, "fix_commit": pr["merge_commit_sha"], "categories": categories,
            "changed_files": files, "changed_lines": pr["additions"] + pr["deletions"],
            "possible_introducing_prs": introduction_candidates(repo, number, pr.get("body")),
            "suggested_complexity": "C1" if files == 1 else "C2" if files <= 5 else "C3",
            "priority": "urgent_review" if {"crash", "data_loss", "security"} & set(categories) else "review",
            "status": "unverified",
        })
    rows.sort(key=lambda row: (not row["possible_introducing_prs"], row["priority"] != "urgent_review",
                               row["repository"], row["number"]))
    return {"searches": searches, "candidates": rows}


def git_environment():
    return {**{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_LAZY_FETCH": "1"}


def git(repo, *args, **kwargs):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, env=git_environment(),
                          timeout=180, **kwargs)


def tree(repo, revision):
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{tree}}",
               capture_output=True, text=True).stdout.strip()


def patch_digest(repo, base, head):
    patch = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-color", base, head, "--",
                capture_output=True).stdout
    return sha256(patch).hexdigest()


def freeze(checkout, base, head, output):
    """Package only two trees and their blobs, with synthetic orphan commits."""
    if output.exists():
        raise ValueError("output checkout must not exist")
    base_tree, head_tree = tree(checkout, base), tree(checkout, head)
    if base_tree == head_tree:
        raise ValueError("base and head contain identical source")
    output.mkdir(parents=True)
    git(output, "init", "--quiet", "--bare", "--template=", ".")
    with TemporaryFile() as pack:
        git(checkout, "pack-objects", "--stdout", "--revs", input=f"{base_tree}\n{head_tree}\n",
            text=True, stdout=pack)
        pack.seek(0)
        git(output, "index-pack", "--stdin", stdin=pack, stdout=subprocess.DEVNULL)
    env = {**git_environment(), "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
           "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
    commits = {}
    for name, source_tree in (("base", base_tree), ("head", head_tree)):
        result = subprocess.run(
            ["git", "-C", str(output), "-c", "user.name=Snapshot", "-c", "user.email=snapshot@example.invalid",
             "commit-tree", source_tree, "-m", name],
            check=True, text=True, capture_output=True, env=env, timeout=30,
        )
        commits[name] = result.stdout.strip()
        git(output, "update-ref", f"refs/heads/{name}", commits[name])
    git(output, "symbolic-ref", "HEAD", "refs/heads/head")
    return {"checkout": str(output), "base": "refs/heads/base", "head": "refs/heads/head",
            "base_commit": commits["base"], "head_commit": commits["head"],
            "patch_sha256": patch_digest(output, commits["base"], commits["head"])}


def review(inputs, model, base_url, max_calls, max_input_chars, max_output_tokens):
    checkout = Path(inputs["checkout"]).resolve()
    if inputs["base"] != "refs/heads/base" or inputs["head"] != "refs/heads/head":
        raise ValueError("use the input manifest emitted by freeze")
    refs = git(checkout, "for-each-ref", "--format=%(refname)",
               capture_output=True, text=True).stdout.splitlines()
    roots = git(checkout, "rev-list", "--all", "--parents",
                capture_output=True, text=True).stdout.splitlines()
    if (refs != [inputs["base"], inputs["head"]] or len(roots) != 2 or any(" " in line for line in roots)
            or git(checkout, "remote", capture_output=True, text=True).stdout):
        raise ValueError("blind checkout must have exactly two orphan commits and no remotes")
    revisions = [git(checkout, "rev-parse", inputs[side], capture_output=True, text=True).stdout.strip()
                 for side in ("base", "head")]
    if any(inputs.get(f"{side}_commit", commit) != commit for side, commit in zip(("base", "head"), revisions)):
        raise ValueError("blind checkout revisions changed after freeze")
    expected = inputs.get("patch_sha256")
    if expected is not None and patch_digest(checkout, *revisions) != expected:
        raise ValueError("blind checkout patch digest does not match the frozen manifest")
    command = [sys.executable, "-m", "marshal_core.cli", "review-git", str(checkout),
               *revisions, "--model", model, "--base-url", base_url,
               "--max-calls", str(max_calls), "--max-input-chars", str(max_input_chars),
               "--max-output-tokens", str(max_output_tokens), "--disable-thinking"]
    result = subprocess.run(command, env=git_environment(), capture_output=True, text=True, timeout=300)
    if result.returncode not in {0, 2} or not result.stdout:
        result.check_returncode()
        raise ValueError("Marshal returned no review report")
    report = json.loads(result.stdout)
    if expected is not None and report.get("patch_sha256") != expected:
        raise ValueError("review report does not match the frozen patch")
    return report


def score(rows):
    groups = {}
    seen = set()
    for row in rows:
        identity = row["case_id"], row.get("repeat", 1)
        if identity in seen:
            raise ValueError(f"duplicate adjudication: {identity}")
        seen.add(identity)
        severity, complexity = row["severity"], row["complexity"]
        weight, verdict = WEIGHT[severity], row["verdict"]
        if complexity not in {"C1", "C2", "C3", "C4"}:
            raise ValueError(f"invalid complexity: {complexity}")
        credit = CREDIT[verdict]
        false_high = row.get("false_high")
        if false_high is not None and (type(false_high) is not int or false_high < 0):
            raise ValueError("false_high must be a nonnegative integer")
        for group in ("all", severity, complexity, f"{severity}/{complexity}"):
            totals = groups.setdefault(group, Counter())
            totals.update({"attempts": 1, verdict: 1, "earned": weight * credit,
                           "possible": weight})
            if false_high is not None:
                totals.update({"false_high": false_high, "false_high_graded_attempts": 1})
    return {group: {**totals, "false_high_graded_attempts": totals["false_high_graded_attempts"],
                    "score": round(100 * totals["earned"] / totals["possible"], 1)}
            for group, totals in groups.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    collect = sub.add_parser("discover", help="search GitHub and emit an unverified candidate catalog")
    collect.add_argument("--repo", action="append", required=True)
    collect.add_argument("--since", type=date.fromisoformat, required=True)
    collect.add_argument("--until", type=date.fromisoformat, required=True)
    collect.add_argument("--limit-per-query", type=int, choices=range(1, 101), default=5, metavar="1..100")
    collect.add_argument("--category", action="append", choices=QUERIES)
    pack = sub.add_parser("freeze", help="build a history-free local input from a preselected revision pair")
    pack.add_argument("checkout", type=Path)
    pack.add_argument("base")
    pack.add_argument("head")
    pack.add_argument("output", type=Path)
    run = sub.add_parser("review", help="send frozen local source to the selected model without search tools")
    run.add_argument("inputs", type=Path)
    run.add_argument("--model", required=True)
    run.add_argument("--base-url", required=True)
    run.add_argument("--max-calls", type=int, default=3)
    run.add_argument("--max-input-chars", type=int, default=95_000)
    run.add_argument("--max-output-tokens", type=int, default=4_700)
    grade = sub.add_parser("score", help="score independently adjudicated results")
    grade.add_argument("adjudications", type=Path)
    for command in (collect, run, grade):
        command.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.command == "discover":
        if args.since > args.until or args.until >= date.today():
            parser.error("specify a valid historical date range ending before today")
        report = discover(args.repo, args.since, args.until, args.limit_per_query,
                          tuple(dict.fromkeys(args.category or QUERIES)))
    elif args.command == "freeze":
        report = freeze(args.checkout, args.base, args.head, args.output.resolve())
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    elif args.command == "review":
        report = review(json.loads(args.inputs.read_text()), args.model, args.base_url, args.max_calls,
                        args.max_input_chars, args.max_output_tokens)
    else:
        report = score(json.loads(args.adjudications.read_text()))
    result = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(result)
    else:
        sys.stdout.write(result)


if __name__ == "__main__":
    main()
