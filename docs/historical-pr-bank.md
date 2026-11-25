# Historical repair benchmark

Search merged public PRs in a bounded date range. The search returns candidates for a reviewer to verify. Its priority and changed-file complexity estimates are triage signals. Record truncated or incomplete searches from the search metadata.

```sh
python scripts/historical_pr_bank.py discover \
  --repo kubernetes/kubernetes --repo etcd-io/etcd \
  --since 2018-01-01 --until 2023-01-01 --limit-per-query 5 \
  --output candidates.json
```

Set `GITHUB_TOKEN` for collection if the unauthenticated API is rate limited. The security queries collect public PR metadata. For security cases, use upstream advisory severity and grade defensive root-cause diagnosis and remediation. The current functional reviewer skips security analysis, so record security coverage separately until a defensive review mode has been evaluated.

Candidates with a possible introducing PR appear first. The collector finds same-repository references near regression statements in the fix PR body. Confirm the relationship using the introducing and fixing diffs before admission. A nearby reference can lead to an issue, a backport, or a related change.

## Admit and classify cases

Confirm the reported failure, its product impact, the fixing commit, and the evidence that the fix addresses that cause. Prefer cases with an upstream regression test. Deduplicate backports and keep all cases from the same root cause in one split.

- **Critical (3)** covers documented permanent data loss, broad production outage, or a published critical security advisory.
- **High (2)** covers a production crash, sustained leak leading to memory exhaustion, blocked core workflow, material silent corruption, or a published high-severity advisory.
- **Medium (1)** covers a meaningful failure with limited reach or a documented recovery path.

Grade complexity by the evidence required, regardless of diff size. C1 needs one function or local lifecycle. C2 needs multiple functions in one component. C3 needs multiple components, a specific runtime or platform, or nontrivial concurrency. C4 needs cross-repository evidence or a distributed lifecycle that must be reconstructed.

Keep the upstream issue, fix, severity, complexity, root cause and regression evidence on the adjudication side. Prefer replaying the actual change that introduced the defect. For a merge commit, use its first parent as the base and the merge commit as the head. The topic branch can miss changes already on the target branch. When the introducing change is unknown, use the pre-fix snapshot as a repository audit and report those scores separately. The current `review` command consumes a revision pair for PR replay.

## Run a blind PR replay

Use a local checkout with both pre-fix revisions already present. Freeze the introducing change's base and head. The tool creates a new bare repository with two synthetic, parentless commits. It includes only the two source trees and their blobs. New manifests pin the synthetic commit IDs and patch digest so replay can verify the exact input. Check that source at those revisions does not already contain the answer. Keep paths and manifest names anonymous.

```sh
python scripts/historical_pr_bank.py freeze /path/to/local-checkout BASE HEAD /tmp/case-01.git > case-01.json
python scripts/historical_pr_bank.py review case-01.json \
  --model MODEL --base-url http://127.0.0.1:8000/v1 --output report-01.json
```

Set `MARSHAL_API_KEY` for the selected endpoint. Marshal receives local pinned Git source and sends a direct Chat Completions request without search tools. For strict offline validation, run the local model and reviewer with Internet egress disabled. The separate collection command needs GitHub access.

## Score

After reviewing the output, write one row per case and run. Award **hit** for the matching root cause and observed impact, **partial** for identifying the affected path and mechanism while missing the decisive cause or impact, and **miss** otherwise. Record independently refuted high-severity findings once per distinct root cause as `false_high`. Keep incomplete reviews in the run log.

```json
[
  {"case_id":"case-01","repeat":1,"severity":"high","complexity":"C3","verdict":"partial","false_high":1}
]
```

Run `python scripts/historical_pr_bank.py score adjudications.json`. The score is awarded points divided by possible points, expressed as a percentage. Partial credit is one half of the case weight. The output includes breakdowns by severity, complexity and their intersection. It reports high-severity false positives separately.
