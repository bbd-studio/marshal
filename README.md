# Marshal

A general-purpose quality-engineering platform. Marshal gathers any project's
quality-engineering content into pluggable Domain Packs, then lands it in a
pre-merge gate through a deterministic CLI, a knowledge core, and executors.
Cowboy is the first Domain Pack bundled in this repository, but it is not the
boundary of the platform itself.

The [bbd-studio fork](https://github.com/bbd-studio/marshal) develops the standalone
functional PR reviewer on the
[`product/standalone-review` branch](https://github.com/bbd-studio/marshal/tree/product/standalone-review).
Use this branch for the cross-repository checks described below. Source collection and
runtime controls have regression coverage, while independent PR evaluation is
still needed to establish finding quality. Treat generated findings as candidates
for reproduction and maintainer review.
Standalone review uses the CLI and a model API. The brain service, worker and
Cowboy integrations described later are optional for this workflow.

This README is the complete guide — how Marshal works, how to install and use it
locally, and how to deploy it (the brain service, the CI action, the reviewer
skill, and the plan-gate MCP server).

## Contents

- [How it works](#how-it-works)
- [Prerequisites](#prerequisites)
- [Install](#install)
- [Command-line usage](#command-line-usage)
- [Standalone functional review](#standalone-functional-review)
- [Concept registry & plan gate](#concept-registry--plan-gate)
- [Deployment](#deployment)
  - [1. The brain service](#1-the-brain-service)
  - [2. The GitHub Action (managed repos)](#2-the-github-action-managed-repos)
  - [3. Reviewer skills (Claude Code + Codex CLI)](#3-reviewer-skills-claude-code--codex-cli)
  - [4. The plan-gate MCP server](#4-the-plan-gate-mcp-server)
  - [5. The dashboard](#5-the-dashboard-review-queue--health--worker)
- [Configuration](#configuration)
- [Repository layout](#repository-layout)
- [Development](#development)

## How it works

- **Risk classification**: judge a change's risk from its repo, diff paths,
  labels, and the full workflow text.
- **Invariant gate**: select, from the Domain Pack, the checks this change must run.
- **Adversarial AI review**: aggregate multi-perspective findings and adjudicate
  them by quorum and skeptic votes.
- **Escape ratchet**: any bug that slips through must be registered as an escape,
  and closing it must produce a permanent check.
- **Knowledge core**: record invariants, escapes, gate runs, audits, and metrics
  in SQLite.
- **Concept registry & plan gate**: model a domain as a tree of weighted,
  code-anchored concepts, and turn a plan into a deterministic, un-gameable
  concept-cost picture before the work starts.

The platform is domain-agnostic; everything project-specific lives in a Domain
Pack. The bundled `marshal_pack_cowboy` provides the rules, invariants, spec
resolution, and concept registry for the Cowboy L1 codebase.

## Prerequisites

- **Python ≥ 3.11**
- **git** (diffs and refs drive classification)
- Optional: **`zizmor`** for `ci-scan` (GitHub Actions security audit) — installed
  via the `ci` extra
- Optional: the **`mcp`** SDK for the plan-gate MCP server — installed via the
  `mcp` extra

## Install

```bash
git clone --branch product/standalone-review https://github.com/bbd-studio/marshal.git
cd marshal
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,ci]"
pytest -q
```

The optional-dependency extras:

| Extra | Pulls in | Needed for |
|---|---|---|
| `dev` | `pytest`, `pytest-asyncio`, `ruff` | running the test suite and linting |
| `javascript` | Tree-sitter and JavaScript/TypeScript grammars | JS/TS cross-repository runtime-import checks |
| `ci` | `zizmor` | the `ci-scan` command (GitHub Actions audit) |
| `mcp` | `mcp` (official SDK) | the plan-gate MCP server |

The core dependencies (`fastapi`, `uvicorn`, `pydantic`, `sqlalchemy`, `httpx`,
`pyyaml`) install with the base package and are what the brain service needs.

## Command-line usage

Every command runs through a thin CLI, with JSON in and JSON out:

```bash
python -m marshal_core.cli <command> [options]
```

| Command | Purpose |
|---|---|
| `classify --repo node --paths ...` | Risk-classify a change, emitting `high` / `mid` / `low` and review dimensions |
| `ci-scan --paths .github/workflows/ci.yml` | Audit GitHub Actions workflows with `zizmor`; degrades to an `escalate` signal when the tool is missing |
| `invariants --repo node --paths ...` | List the invariants that apply to this change, with their runnable commands |
| `review-quorum --findings-json ...` | Aggregate multi-perspective review findings — low-confidence noise is dropped, high-severity conclusions are escalated |
| `review-api <patch-file>` | Review functional changes through an API-key model and return candidate findings and per-lens outcomes |
| `review-verify --votes-json ...` | Adjudicate each finding with a skeptic vote; with `--run-id` (+ optional `--findings-json`), also record each finding's adjudication chain into the review trace |
| `review-run-open --change-ref ... --host ... --model ...` | Open a review-trace run: record who (host/model/skill git rev) reviewed what; returns the `run_id` to pass to `review-verify` |
| `review-run-close --run-id ... --status complete\|degraded --evidence-json ...` | Close a trace with a reproducible evidence manifest; `complete` is rejected while a lens, command, or external scan is unresolved |
| `review-run-show --run-id ...` | Read back the run provenance, evidence manifest, and finding-level adjudication chain |
| `finding-verdict --finding-id ... --verdict accepted\|rejected\|modified` | Record the human's final verdict on a traced finding — the ground-truth label |
| `spec-source --ref CIP-3` | Resolve a spec reference to its location in the domain source |
| `spec-requirements --ref CIP-3 --spec-root <repo>` | Extract RFC2119 requirements from the spec text |
| `conformance [--spec-root <repo>]` | Emit the spec-to-invariant coverage matrix; with a spec root, report CIP coverage and gaps |
| `reconcile-invariants [--apply] [--verify]` | Reconcile the demand-driven DB registry against the full pack catalog: report (and, with `--apply`, seed) the invariants no PR has exercised yet, plus per-repo coverage gaps. `--verify` runs each anchor test first and seeds only the green ones. Dry-run by default |
| `ratchet-open --escape-id ... --desc ...` | Register a quality escape |
| `ratchet-close --escape-id ... --spawned-check ... --inv-json ...` | Close an escape and register its permanent check |
| `gate-record --change-ref ... --verdict pass` | Persist a gate result |
| `metrics` | Summarize the quality metrics in the knowledge core |
| `worktree-diff [--repo-root ...] [--base ...]` | Collect one local diff including committed, staged, unstaged, and untracked content; auto-detect the remote default branch or require `--base` rather than silently omit commits |
| `setup [--host claude|codex]` | Install all reviewer skills for Claude Code and/or Codex, then run health checks |
| `concept-tree --concepts-dir ...` | Render the Domain Pack's concept hierarchy (importance, code-anchored vs spec-only) as a tree |
| `concept-list --concepts-dir ...` | List concepts with their metadata (importance, parent, anchors, spec refs) |
| `plan-cost --concepts-dir ... --touches ...` | Compute a neutral, deterministic concept-budget for a plan — weighted cost, blast radius, highest tier touched; never recommends do/don't |
| `onboard-estimate --repo ...` | Dry-run cost gate before onboarding a repo's HEAD into a concept registry |
| `onboard-detect --repo ...` | Deterministically detect concept signals from a repo's structure |
| `onboard-report --concepts-dir ...` | Produce the onboarding snapshot (concept pages + tech-debt) for human acceptance |

Examples:

```bash
python -m marshal_core.cli classify \
  --repo node \
  --paths execution/src/execution/transaction.rs

python -m marshal_core.cli invariants \
  --repo wallet \
  --paths src/lib/cbor.js

python -m marshal_core.cli ratchet-open \
  --escape-id esc-001 \
  --desc "encoding roundtrip missed malformed CBOR" \
  --root-cause determinism-gap
```

## Standalone functional review

The Python API and the `review-api` command accept a unified diff and optional related source excerpts.
Point them at a Chat Completions provider that supports JSON object responses. The key comes from
`MARSHAL_API_KEY`. For example, review the tracked changes since `HEAD` with DashScope.

```bash
export MARSHAL_API_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
export MARSHAL_MODEL=glm-5.2
read -rsp 'Marshal API key: ' MARSHAL_API_KEY
export MARSHAL_API_KEY
git diff --no-ext-diff HEAD -- | python -m marshal_core.cli review-api - --disable-thinking
unset MARSHAL_API_KEY
```

For DeepSeek's direct API, set `MARSHAL_API_BASE_URL=https://api.deepseek.com`
and `MARSHAL_MODEL=deepseek-flash`. The same `--disable-thinking` option
sends DeepSeek's native thinking control.

### Reviewing a PR with dependency source

After configuring the provider variables above, install the JS/TS parsers and
review a local target checkout with the relevant dependency release tags:

```bash
pip install -e '.[javascript]'
python -m marshal_core.cli review-git /path/to/target BASE_SHA HEAD_SHA \
  --dependency-source '@example/sdk=/path/to/sdk-source' \
  --split-large-patch --max-calls 12 --review-timeout 300 > review.json
```

Replace the package alias with its actual npm name. Both target commits and the
dependency's tagged source objects must already be available locally. Repeat
`--dependency-source` for additional dependencies; source acquisition is manual.
For Python build-profile checks, use the Python package name as the alias instead.
No manifest is required for these automatic checks.

Inspect both the overall `status` and `cross_repository` in `review.json`:

| Cross-repository status | Meaning |
|---|---|
| `not_configured` | No dependency source checkouts were supplied. |
| `not_applicable` | No supported changed import or dependency configuration was selected. |
| `checked` | The selected supported checks completed within the declared scope. |
| `partial` | Some checks or evidence were unavailable, unsupported, or omitted by budget. |

`checked` does not mean all dependency behavior has been checked. Inspect `checks`
for selected versions and source commits, `candidate_count` and `candidates_sent`
for evidence delivery, and `omitted_candidates` for budget exclusions. Raw
`versioned_import_candidates` describe source-backed compatibility candidates;
they are separate from model `findings` and do not establish operational impact.
When full Node ESM dependency excerpts exceed the budget, Marshal can send the
verified import candidate and local consumer evidence. `compacted_candidates`
records the pinned paths and hashes of excerpts omitted from the model input.
The CLI exits with 0 for a complete report, 2 for a degraded report that must be
inspected, and 1 for invalid input or configuration. A degraded report can retain
useful findings; an empty report with partial coverage is not an all-clear.

Before opening an issue, comment, or repair PR, reproduce the claimed failure,
check a working control, and confirm that the current upstream PR head still
contains the problem. The command generates a local report and does not publish
to GitHub.

Code checkpoint `3f25a83` passed 859 tests, with 17 skipped and one expected-failure
test passing unexpectedly. This validates implementation behavior, not the
reviewer's recall or precision on unseen PRs.

Use `python -m marshal_core.cli review-git /path/to/checkout BASE HEAD` to
investigate a revision pair without an evidence manifest. The model can request
literal searches and source excerpts from the tracked files at either pinned
revision. Repository-wide searches for a bare identifier give exact declarations
and matching filenames priority in returned excerpts, even when a file contains
earlier references. The last call reviews the
patch and retrieved evidence. `--max-calls`
counts both investigation and review calls, and the result includes the lookups
and investigation usage. The checkout must have the relevant Git objects locally.
Go investigations can specify `receiver` and a method name as `term` to look
up a declaration on that receiver type.

For whole-patch reviews, `--trace-workflows` guides the investigation through
the producer and consumer of changed state. A source search also returns a
bounded excerpt from the other pinned revision. This can help verify which
version of a value reaches a worker, an external dependency or a later
lifecycle step. The flag uses the existing investigation call budget.

Use `--typeorm-archive PATH` with a local TypeORM npm release to check changed
explicit column types against that release's PostgreSQL driver. Marshal matches
the direct dependency and archive integrity in the pinned lockfile, including
pnpm v9 workspace catalogs. The report records which review group received the
evidence. Verify PostgreSQL entity registration when assessing startup impact.
Use `review-git --value-fixtures fixtures.json` to include paired runtime results.
The fixture file uses the same format as `review-api --value-fixtures` and must use
the resolved base and head commit IDs and the digest of the full Git diff.
When grouped review cannot fit all fixture observations within the request or
call budget, it preserves patch coverage and prioritizes regressions and fixes
in model requests. The report keeps all local check results and lists
`omitted_check_ids` for groups with reduced observation coverage.
Add `--dependency-source PACKAGE=CHECKOUT` for a reusable local source checkout
with release tags. Marshal compares newly required named Python imports against
exact pins it finds in tracked build YAML. Model investigations can also search
the supplied tagged releases. Available tags describe source access and do not
imply that a project deploys each version.
Cross-repository checks also run when `--split-large-patch` groups a large diff.
Dependency candidates and their pinned source are routed to relevant changed files.
Grouped planning can retain dependency evidence when large runtime observations
must be reduced in the model request.
If a supported compact dependency excerpt preserves more verified regressions,
Marshal sends the structured candidate and records the omitted excerpts.
Both whole-patch and grouped planning can compact an earlier dependency's
excerpts to fit another structured candidate.
When evidence cannot fit the character or call budget, it is listed under
`cross_repository.omitted_candidates`; the review is degraded rather than silently
claiming full coverage. Ordinary reviews report the same coverage information.

For JavaScript and TypeScript, install `pip install -e '.[javascript]'` and supply
the npm package name as its source alias, for example
`--dependency-source @example/sdk=/path/to/sdk-source`.
For changed npm lock entries or manifest ranges checked through that source, Marshal can include
the owning manifest's declared range and whether the locked version satisfies
it. These checks cover stable versions and the supported exact, wildcard,
caret and tilde declarations. The report records prompt delivery by unit.
For a stale importer with a supported recorded range, the report identifies
both declarations and compares the pinned version to the live manifest.
Marshal checks added static named/default imports and unchanged consumers affected
by a dependency pin change. Configuration changes include consumers under the
changed configuration directory. Large scans narrow the file list to quoted
references to the dependency and prioritize modified source before applying the
scan cap. The npm scanner resolves direct exact `package.json`
versions or Node's nearest installation in npm `package-lock.json` v2/v3, including
nested workspace installations. Supported locked ranges are exact versions, full
three-component `^`/`~` ranges and `*`, with conservative prerelease handling.
The provider checkout must contain the matching release tag and a root
`package.json` with the same package name and version.
For lockfile-only changes, the finding evidence cites the selected dependency's
version line. It can cite an existing version when an installation is removed
and resolution falls back to that version.
Grouped reviews send dependency candidates and their anchored excerpts to groups
that show the cited line. An anchor outside the displayed diff uses file scope.
Anchored dependency evidence is budgeted separately by dependency and location,
so a large excerpt can be omitted while other evidence from the lockfile is sent.

The JS/TS check models Node ESM runtime exports: literal entries and subpaths,
ordered nested `node`/`import`/`default` conditions, and bounded relative
named/star re-export graphs. An unmatched nested branch falls back to later
conditions. A selected `null` branch blocks resolution.
Export target arrays try alternatives in order during target selection. Once
a path is selected, its file and exports are checked without trying a later
target. Empty or exhausted targets preserve their blocking outcome.
`blocked_package_export` records the blocking package.json line, subpath and
condition chain. A top-level `exports: null` uses legacy entry resolution.
Exact subpath mappings take precedence over single-star patterns. Among
matching patterns, Node prefers the longest prefix before the star and then
the longest full key. A missing mapping or an unmatched condition is recorded
with its own reason in `blocked_package_export`.
Each module in a re-export graph is parsed once per selected release and entry.
Source scanning uses its own per-file byte limit, independently of the model
input budget.
For local named export clauses, the scan checks module-scoped bindings.
`export_binding_failure` identifies the undeclared binding and the source line
that prevents the provider module from linking.
For named re-exports, the same record includes the resolved `target_path` when
the requested member is absent from the target's checked exports.
`module_path_failure` records a relative re-export or static import target
absent from the pinned Git tree. The static import check covers explicit JS
paths in the scanned modules, including side-effect imports. Missing Git
objects and paths through symlinks remain coverage gaps. The installed artifact
may supply files generated during packaging.
If a Git review reports `missing_entry` or `archive_imports`, run
`review-package-entry REPORT ARCHIVE` with a local npm tarball. Marshal records
`archive_imports` when reviewed imports select a new or changed npm lock digest.
The command matches the nominated archive's package name and version, resolves
the entry using its manifest, and records the result with the archive SHA-256.
When the report records requested members, the command also checks their
supported static Node ESM exports and records any known linking failure.
When the selected npm lock entry includes `integrity`, Marshal checks the exact
tarball bytes against the strongest supported digest listed in that entry
(SHA-256, SHA-384, or SHA-512). A mismatch or unsupported integrity record
leaves the entry and export checks unavailable. Without a lock digest, the
result describes only the nominated tarball.
The original review report stays intact.
For supported relative ESM targets, the scan also checks requested named and
default members. `import_binding_failure` records the target and local alias.
The scan resolves these references after computing exports, so ordinary import
cycles can reuse a known export surface. CommonJS imports retain path checks.
`ambiguous_export` records distinct bindings exposed under one name through
star exports. Forwarding paths to the same binding agree, and explicit exports
take precedence. The report identifies the affected named reference.
Type-only imports are excluded. Published entry files must exist in the selected
Git tree; Marshal does not build or execute dependency code to obtain them.
The `cross_repository` report lists selected versions, source commits, checks,
and explicit gaps. Missing parsers, source objects, unsupported resolution and
budget omissions make configured coverage partial and the review degraded.
CommonJS, browser-specific conditions, pnpm/Bun lockfiles,
provider monorepo package discovery, automatic repository downloads and installed
npm artifact verification remain outside this check's scope. Local Git source is
evidence of that source revision, not proof that an npm artifact is identical.

Run `pytest -q tests/test_review_cross_repository.py` to replay the public-entry
multi-repository controls, whole/grouped budget comparisons and an independent
Node missing-export/working-export control. These tests validate evidence
collection and routing; model recall still requires independent PR evaluation.

For JavaScript workspace imports, Marshal can read exact npm resolutions from
Yarn lockfile formats 8 and 10. It checks the owning workspace's direct
declaration and uses the selected local dependency release for export checks.
Git review also traces newly returned zero values through a bounded set of
Python callers to operations that divide by them. The raw
`static_value_candidates` include pinned source locations for the trace.
They are separate from model findings and require a reachable runtime scenario.
Git review also traces boolean defaults introduced by omitted-option guards.
When a related unchanged Python module reads the same flags, its pinned
source and the two defaults are included as `static_option_candidates`.

Use `--split-large-patch` to review a Git diff that exceeds the single-request
character limit. Marshal keeps a file's hunks together when the character and
call budgets allow. It separates implementation and support files when possible
and reports the number of completed groups.
Paired runtime evidence counts toward the character limit and follows its tagged
files into the review groups.
This path uses the diff in each group as its source. A failed group produces
a degraded result, with findings retained from groups that finished.

`review-git --compact-binary-headers` can send a reversible inventory of
standard Git binary diff headers to reduce prompt size. Text diffs, original
patch digests, and explicitly requested group boundaries stay intact. Without
`--split-large-patch`, the compact request can qualify for the usual whole-patch
investigation even when the raw diff exceeds the character limit. Git supplies binary
metadata such as paths, modes, and object IDs. The output field
`compacted_binary_headers` identifies which requests used the inventory.

For whole-patch Git review, `--review-timeout` reserves time for a final
request before investigation starts. The reserve is half the time then
remaining, capped at the per-request timeout. Investigation requests and
their transport recovery share the earlier deadline.

For host-observed runtime evidence, use `--check-stdlib` or
`--check-native-contracts`. The standard-library option includes
`io.TextIOWrapper` observations for closing, releasing, or detaching a wrapper
over another stream's buffer. It also traces matching CPython worker-recycle
dispatch when a stale idle permit can suppress replacement and records
verified direct-replacement repairs. The native option also supplies standalone
YAML indentation measurements for matching changes to Rust literal block writers.
It supplies Go decimal round-trip measurements when changed float formatting
feeds a text unmarshaling callback.
It also identifies matching Go value-map lookups that pass the address of a
local struct field, supplies an independent mutation control, and shows
recognized writebacks to the matching key in the current or base source.
It traces early close through the Go in-process store adapter when a matching
proxy cancellation leaves an `iter.Pull2` producer suspended. It also traces
matching bucket merges whose row limit can bypass reader cleanup.
For matching TypeScript Promise trackers, it can trace Set registration and
cleanup identities through a newly constructed local import.
For matching TypeScript module walks with a Vite 7.3.1 dependency declaration,
it can attach measured pending-transform reuse and shared-leaf controls.
It includes pinned parameter order at recognized Rust constructor calls that
reverse adjacent arguments with the same declared type.
For a recognized Polars slice call with an early length cap, it compares
row counts using the pinned bounds helper. Supported caps include
`usize::min`, length methods with a pinned `usize` field, and absolute
`std::cmp::min` or `core::cmp::min` calls. When the optimizer, executor
and sorting branch match, the report also locates the public tail path.
The slice check follows a short chain of immutable length bindings within
the same branch and reports where the forwarded length was capped.
For matching .NET configuration code, it traces the JSON empty-array
marker into the reflection binder and records the affected interface or
matching repair.
It also checks the generated `.NET GetValue` guard against the pinned
emitter and generated baselines, with structured outcomes for matching
repairs that restore parsing of explicitly empty values.
For a matching reflection `byte[]` branch, it records how repeated
binding changes existing bytes and distinguishes empty from missing input.
For matching .NET GetValue emission rules, it checks the pinned generated
baselines for empty-string handling and records null-only guard repairs.
With a supplied tagged dependency checkout, it can also show PHP trait methods
shared with a newly declared project method and direct trait imports of that method.
For PHP formatting loops, it can trace a newly added prefix recount to the
byte offsets captured before the loop.
For matching Python expression wrappers, it can show inherited rewrites that
replace false-valued children with `None`.
It also supplies pandas label-alignment measurements at recognized
`DataFrame.update` call sites. Whole-patch review can include a pinned
cross-file call to the enclosing function when it resolves the import.
For matching pandas `read_fwf` changes, it traces explicit-width
projections through the parser dispatch and reports the selected-name
check and its downstream invalid-count control.
It also tracks the default `'infer'` value up to the parser's width inference
and records early validation that counts the placeholder's characters.
For Python and Cython validation, it supplies measured NumPy behavior when
a changed finiteness check reads the input after a recognized float64 conversion.
For matching NumPy binary-membership checks on Series, it includes measured
duration and numeric comparisons from two tested dependency combinations.
For Markdown, it supplies closing-fence measurements when a changed JSX or TSX
template adds a directive on the same line before Markdown rendering.
If the template interpolates a directive label, separate label measurements
may also fit the request budget.
`--check-stdlib-call-context` also considers
unchanged calls in edited Python functions. Changed `isinstance` guards for
`io.BytesIO` and `http.client.HTTPResponse` can select fixed read sequences
that distinguish reaching EOF from closing a stream. This option supplies pinned tuple ordering
observations for matching list-building paths. In grouped reviews, ordering
observations are sent only with the matching hunks and within the input limit.
It can also trace a default selector's close and poll methods into a loop and
attach the observed behavior of the local selector backend. When space allows,
it includes the tuple shapes returned by directly resolved registration
factories and the corresponding selector-entry unpacking. Grouped reviews can
use spare calls to split complete hunks and make room for lifecycle evidence.
The report's selector lifecycle observations include the source method that
contains the loop.
`--stdlib-python` accepts an
absolute path to a trusted interpreter for cross-version observations.
`--check-finding-examples` checks Python call signatures in report examples
against the pinned source and adds the results to `example_validation`.
It also records the result of supported JavaScript string examples in
`literal_example_observations`. This covers `split` with unescaped,
printable ASCII literals and direct split callbacks with a literal default input. A callback
observation describes only the string operation inside the callback.
`review-git --check-css-contracts` supplies fixed Chromium measurements for
matching changes to intrinsic width and nested selectors. The measurements
describe standalone fixtures. The reviewer checks whether the same style and
element relationships apply in the patch.

Use `--context path/to/excerpts.txt` to supply caller or contract code. Each lens receives the
selected diff and excerpts. The caller chooses what source to send to the provider. Libraries can
import `marshal_core.review_api.review_patch` and supply a model adapter implementing
`ReviewModel`. A model adapter must support concurrent calls when multiple lenses are selected.
Use `--scope file` to give each Git file diff its own review and `--max-calls` to cap the total
number of model calls. The default reviews the whole patch together, so a lens can trace changes
across files.

Use `review-evidence` to assemble source from the patch repository and its
dependencies alongside paired runtime observations. The manifest declares
`repository`, `base_revision`, `head_revision`, and `checkouts`, a map from
repository identifiers to local Git directories. Each `sources` entry supplies
its `repository`, `role` (`base`, `head` or `dependency`), file `path`,
and inclusive `start_line` and `end_line`. Add `revision` for a dependency
and `paths` to associate the excerpt with changed files. The bundle records
the resolved commit and content digest for each excerpt.

Set `import_trace` on the manifest to collect Python import context from
changed import statements. Supply `anchors` such as an operator name from a
traceback. Optional `conditions` map Python guard expressions to observed
Boolean values for the environment, and `dependency_revisions` pins additional
repositories listed in `checkouts`. For example:

```json
{"anchors":["torch.ops._C.rms_norm_static_fp8_quant"],"conditions":{"current_platform.is_rocm()":false}}
```

The tracer reads tracked Python at the selected commits and follows standard
imports and package initializers. Keep the selected commits' Python blobs
available in the local checkouts. Use the paired runtime results to verify
the failure under the intended conditions.

Use `native_import_compatibility` to find new imports that reach eager
native operator reads. Supply the Python `namespace` (for example
`torch.ops._C`), an `environment` label, the selected build's
`registry_paths`, and comparator `reference_paths` at the reviewed
commit. Use `registry_namespace_aliases` for build macros that stand in for the
namespace. The scan compares literal C++ registrations in that namespace and
follows new Python imports to operators present in the comparator and
absent from the selected registry. Supply known `conditions` for platform
branches. Pair the results with runtime checks when the build's behavior
needs verification.

Use `dependency_import_compatibility` to compare newly required Python
imports across build profiles with different dependency pins. Supply the
build YAML file as `config_path`, the local `dependency_repository`
identifier, its Python `package` prefix, and a `versions` map from YAML
pin strings to Git revisions. Each entry in `profiles` supplies a
`version_path` of exact YAML keys and optional Boolean `conditions`.
For example, `{"xpu":{"version_path":["vllm","xpu","vllm_ref"]}}` selects
the pin for one profile. Include at least two profiles for comparison.
The bundle reports `versioned_imports` when a newly required named import
is absent from one pinned version's source and explicitly bound in another.
The scan covers changed import lines and attaches the configuration and
dependency source to each candidate.

Use `requirement_import_compatibility` to check a dependency pin change in
an existing pip requirements file. Supply `config_path`, the upgraded
`distribution` and its Python `package` prefix, `dependency_repository`,
and a `versions` map for the old and new pins. Each entry in `consumers`
supplies its `distribution`, local `repository` identifier, a `revisions`
map from pins to Git revisions, and Python `paths` to scan. The check
requires unique, unconditional exact pins for both distributions and
the same consumer pin on both sides. It anchors the candidate to the
changed requirement and attaches the consumer import and provider source.
A missing provider submodule is also reported when its parent is a
tracked package and the pinned source has no replacement for the module.

Use `readonly_output_compatibility` to trace new Python calls that
pass a dependency result as an explicit `out=` buffer. Each entry in
`contracts` declares the qualified `producer`, an optional returned
`attribute`, qualified `writers`, dependency `repository` and
`revision`, a named `environment`, and pinned source ranges under
`sources`. The scan follows direct calls and local aliases in changed
Python files, and attaches the producer, write site and dependency
excerpts. Pair these candidates with runtime fixtures for the relevant
input types and dependency versions.

Use `revision_affinity` to check explicit revision arguments to artifact
loaders. Each rule declares the Python `path` and `loader`, the repository
and revision argument names or positions, and a `revisions_by_repository`
map between the repository selectors and their revision selectors. The
scan identifies a changed call using another declared repository's
revision. Add source excerpts for selectors implemented in other files,
and runtime fixtures with separate repository revisions to verify the
effect on the loader.

Set `"import_removals": {}` on a manifest to look for required Python imports
of removed modules. This checks callers of files deleted by the patch and
new imports of module paths present in earlier Git history. Use
`import_removals.dependency_revisions` to include pinned repositories that
consume the removed module. Optional `conditions` select known environment
branches.

Set `import_removals.include_exports` to `true` to also compare named
exports in changed Python providers. This follows explicit imports in the
selected caller repositories and recognizes ordinary assignments,
re-exports and supported literal lazy registries. An explicit import can
still resolve a name that was removed from `__all__`.

The bundle and review result retain these source-backed candidates alongside
the original import line and former module revision. A paired runtime check
can confirm whether an import actually fails. The scan focuses on explicit
module imports on known import-time paths, leaving conditional fallbacks and
dynamically resolved imports for further review.

Set `"call_compatibility": {}` to compare explicit keyword calls with changed
Python signatures. Add pinned callers through
`call_compatibility.dependency_revisions`. The scan follows explicit imports,
proven public re-exports and simple single-base constructor calls. It also
follows same-file constructor wrappers that forward `**kwargs` with optional
literal-key `setdefault` calls. A finding
requires the complete call shape to bind on base and reject a named keyword
on head. The bundle reports these under `call_candidates`. Use paired
runtime checks to establish the effect on the caller.

Set `launch_compatibility` to compare a pinned argparse registry with
deployment arguments. Supply the registry's `registry_path`,
`registry_function`, and `launchers`. Each launcher declares its
`repository`, `path`, and `format`. Shell commands and Kubernetes-style YAML
use a literal `command` prefix. For a Go `go_append` launcher, supply the
`argv_variable` used in statements such as `args = append(args, "--flag")`.
Supply a pinned `revision` for an external or historical launcher.

The comparison includes literal long options and Boolean optional aliases.
Each candidate carries the old registration and the pinned launcher line.
Paired parser checks can establish whether the change blocks startup.

Use `helm_duration_compatibility` to compare a new Helm requirement
with a pinned Go duration flag. Supply `template_path`, `consumer_repository`,
`consumer_revision`, and `consumer_path` for the Go flag declaration.
The scanner recognizes literal Helm value checks that call `fail` and can
identify a required nonzero number missing a duration unit. The candidate
includes the demanded value and the pinned consumer's flag declaration.

```bash
python -m marshal_core.cli review-evidence change.diff manifest.json --value-fixtures fixtures.json > evidence.json
python -m marshal_core.cli review-api change.diff --evidence-bundle evidence.json --prioritize-impact
```

Fixtures can record an `environment` and an `impact` of `startup_blocked`,
`workflow_blocked`, `data_loss` or `wrong_result`. The result includes
`verified_regressions` for linked checks that pass on base and fail on head.
When any linked checks fail on both revisions, their observations appear under
`verified_persistent_failures`. A linked check explicitly marked `not_applicable`
on base and failing on head appears under `verified_newly_applicable_failures`.
Each entry retains the input, results on both
revisions, and any recorded environment and impact. For value fixtures, a local
`contract` field retains the expected value, exception, or comparison rules.
This field stays in the local evidence and report. The impact option
prioritizes consequential fixtures and model findings, including when a
model lens omits a verified check.

Add `--explain-measured-regressions` to `review-api --evidence-bundle` to spend one
additional model call explaining fixtures that pass on base and fail on head.
Each accepted finding cites a changed location and includes the exact fixture input
and both recorded outcomes in `measured_evidence`. The ordinary review lenses also run.
If the model cannot explain a fixture, its measured result remains available in
`verified_regressions`.

Add `--recheck-empty` to compare reachable branches and state changes after an empty
report. This spends one additional model call, plus a verification call if the
follow-up proposes severe findings. Severe drafts without confirmation stay in
`empty_review_recheck.unconfirmed_severe` for inspection. The report records both
calls' status and token usage.

Use `review-api change.diff --observations observations.json` to include local execution
results in the model input. The file contains `patch_sha256` (SHA-256 of the supplied diff),
`base_revision`, `head_revision`, and an `observations` array. Give each entry the same
`input` and its `base` and `head` outcomes as JSON values. Run the fixture on both revisions.
The caller chooses which inputs and results to send to the provider. The report records the
revision pair, observation digest, and row count. The Python API accepts a
`ReviewObservations` object through the `observations` keyword.

Each observation can include `"paths":["path/in/repo.py"]`. With file or hunk scope, Marshal
sends that row only to units containing one of its paths. Omit the field for a row relevant to
every unit. Use exact repository-relative paths from the diff, including either name of a
rename. The report includes the observation count and context digest for each unit when paths
are supplied. A unit with linked checks also lists their IDs.
An observation with one path can also set `head_line` to a line shown in that file's
head-side patch. Marshal sends it only to the units that show that line.

Use `--scope hunk` for a Git diff that exceeds the input limit. Marshal batches complete hunks in
order and keeps their original file headers and line coordinates. The input limit includes
related source and execution observations. Marshal validates the complete plan before starting
any calls. A single hunk or file section that exceeds the limit is reported as an input error.

Use `--trace-edge-cases` to request concrete base and head outcomes from the edge-case lens.
This reuses its existing call. Each response reports whether the requested behavior comparisons
were returned. The comparisons are model predictions and can guide executable checks.

Use `--checks evidence.json` to include results from tests already run on base and head. The JSON
contains the diff's `patch_sha256` and a `checks` array. Each comparison has an `id`, a `title`,
and `base` and `head` observations. Each observation has a `revision`, a `definition_sha256`
covering the test, inputs and configuration, a `status` of `pass`, `fail`, `skipped`, `error` or
`not_applicable`, and an `evidence` reference or summary. A comparable pass on base and failure on head is
reported under `checks.regressions`. The check records stay in the local report.
When also supplying execution observations, use the same base and head revisions in both inputs.
An observation can include a `check_id` from `--checks` when the check exercised the same
fixture. Marshal sends its comparable base/head statuses and change classification alongside
that row. It uses the statuses to ask the model to distinguish a repaired failure from a
failure on head. The check's evidence text stays in the local report.
The `verified_controls` report field retains the input and both recorded
outcomes for linked checks that pass on head, including checks for repaired behavior.
`review-control-references REPORT DECISIONS` checks references in an advisory JSON
object with a `findings` array. Each entry contains the finding `key`, a `decision`
of `keep` or `refuted`, a `reason`, and an optional `check_id`. A valid reference
identifies a passing check supplied to the finding's review unit. Confirm that
the control exercised the claimed trigger before using it to assess a finding.

Use `review-api change.diff --value-fixtures fixtures.json` when the test runner can
produce both outcomes together. The file contains `patch_sha256`, `base_revision`,
`head_revision`, `definition_sha256`, and a `fixtures` array. Each fixture has an
`input`, optional `paths` and `head_line`, and a `check` in the format accepted by `checks-values`.
Marshal evaluates the check and links the same recorded outcomes to its result. Checks
whose outcomes are incomparable stay in the local report. Additional evidence files can
still be supplied with `--checks`. Python callers can use `build_value_fixture_evidence`
from `marshal_core.review_value_fixtures`.

Optional `base_details` and `head_details` objects attach observations from the same
fixture runs, such as diagnostics, output shape, or a state trace. The `check` field
continues to determine the pass/fail comparison.

Direct fixtures and linked `--checks` with `--observations` also retain verified
failures in the same `verified_*` report fields when present.
Set `--review-timeout SECONDS` with `review-api` to set a total model review budget
and enable one shared recovery attempt. Attempts are recorded under `provider_retries`.

Repeat `--checks` to include independent evidence files in one review, or pass a sequence of
`CheckEvidence` objects to `review_patch`. The files must refer to the same diff and distinct
base and head revisions. Identical checks with the same ID appear once. Conflicting IDs or
revision pairs fail before the reviewer API is called. Use `combine_check_evidence` to produce
a reusable combined JSON report without running a review.

#### Recorded functional benchmark

After installing Marshal, run `python scripts/replay_functional_benchmark.py` from a checkout
to replay the recorded test observations. The JSON report includes the fixture digest, upstream
revision pairs, historical misses, normal control alerts, and issues found in every repetition.
The script uses the local evidence engine and needs no API credentials or upstream checkouts.
The fixtures contain recorded outputs and local fault injections. Historical source runs are
identified by their patch and observation artifact digests. A case mismatch exits with status 1.

Run `python scripts/replay_planning_benchmark.py` to replay the full input-planning
loop from recorded fixture outcomes. This benchmark covers masked targets, partial
captures and retries. It checks the expected baseline and current outcomes under a
shared execution cap. The fixtures cover each input in the declared finite domains.
Replay needs neither upstream checkouts nor an API key.

Use a base status of `not_applicable` when a check covers a capability that is unavailable on
base. Record the reason in its `evidence`. A matching check that fails on head appears under
`checks.newly_applicable_failures`. A matching check that passes on head has comparison
status `newly_applicable_pass`, so linked observations can provide a passing control.

Comparable checks that fail on both revisions appear under `checks.persistent_failures`.
The list describes the check outcome across the patch. Use each side's evidence to determine
whether the failure has the same cause. Use `checks-repeat` or `checks-value-trials` first when
you want to require repeat observations.

For expected-value, expected-exception and numeric relation checks, `checks.outcome_changes`
lists comparable checks that switch between returning and raising or change exception type.
Each side records its outcome kind and, for an exception, its type. Exception messages remain
in the evidence. A changed outcome can accompany a repair, a regression or a persistent
failure. Repeated reports retain the outcome kind and type when the comparable observations agree.

For CI systems that already produce JUnit XML, `checks-junit` prepares the evidence file.
Supply a digest for the shared test definition, inputs, environment and configuration.

```bash
python -m marshal_core.cli checks-junit change.diff \
  --base-report base.xml --head-report head.xml \
  --base-revision "$BASE_SHA" --head-revision "$HEAD_SHA" \
  --definition-sha256 "$TEST_DEFINITION_SHA" > evidence.json
```

Tests are paired by classname and name. Missing, skipped and setup-error cases are reported as
incomparable. Run each CI matrix separately if its reports reuse the same test names.

Add `--evidence-bundle REPOSITORY` to emit a bundle for `review-api --evidence-bundle`.
The bundle links comparable changed verdicts and persistent failures to their test names
and diagnostics. If all comparable tests passed, it includes a passing control.
The complete set of checks is included in either format.

With an evidence bundle, use `--test-checkout CHECKOUT --test-side base` or
`--test-side head` to attach Python test definitions from the revision that supplied
the tests for both runs. Use resolved commit IDs for the two revisions. Marshal
locates definitions by JUnit classname and test name in the tracked tree.

Pass `--base-not-applicable checks.json` to declare checks for capabilities unavailable on base.
The file contains an array of objects with `classname`, `name` and `reason`. `classname` may be
omitted if the tests have no classname. The declaration must identify a test in the head report
that was skipped or absent on base. For example, the file can contain
`[{"classname":"export","name":"preserves_dates","reason":"CSV export is introduced by this patch"}]`.

Python callers can use `marshal_core.review_python_calls.python_call_evidence` with observed
`inspect.Signature` objects from base and head. Declare the positional count and keyword names
that an existing caller expects to pass. For code that filters kwargs using the target's named
parameters, set `filter_named_keywords=True` to record when the filter would discard a keyword.
Filter mode checks keyword retention. Use a separate shape for binding. A wrapper can accept
additional arguments through its body, so use a behavior test for wrapper forwarding.
Pass the returned evidence to `review_patch(..., checks=evidence)`.
Serialize it with `evidence.model_dump_json()` for `review-api --checks`.

Run `python-keyword-witnesses base.py head.py Class.method` to propose minimal calls for
keywords explicitly declared on one revision. Each entry shows whether the exact call binds to
a named parameter, goes into `**kwargs`, or is rejected on each revision. Its `shape` can be used
with `python_call_evidence`. Source methods produce unbound shapes, which include the receiver
when present in the signature. Python callers can use `python_keyword_witnesses` with observed
signatures. Execute calls that route through `**kwargs` to determine whether the keyword is used.

Run `python-positional-witnesses base.py head.py Class.method` to find changes to occupied
positional slots. The report gives the zero-based slot and its parameter on each side, plus
the exact call shape and whether it binds. Named parameters, `*args`, and unavailable slots
are distinct. Multiple changed slots that use the same call shape share one witness.
Source methods include the receiver. Python callers can use `python_positional_witnesses`.
Execute the proposed call to establish whether a change in binding affects behavior.

Run `python-callsite-shapes caller.py Class.method target` to extract calls with the exact
callee spelling in a function body. Use `--implicit-positional 1` when comparing with an
unbound method or constructor, or when the target signature includes an argument already
supplied by a partial. The report lists source locations and reusable `PythonCallShape` records.
Literal tuple, list and string-key dictionary expansions are supported. Dynamic unpacking
and duplicate keywords are reported as unresolved. The extractor skips nested scopes.
Python callers can pass the shapes from `python_callsite_shapes` to `python_call_evidence`.

For an observed execution, use `--unpack-bindings bindings.json` to resolve dynamic expansions
in that source snapshot. Use the unpack location reported under `unresolved` as the key. Provide
the number of positional items for `*args` and the list of keyword names for `**kwargs`.
Omitted bindings stay unresolved, and unused locations are rejected. These shapes describe the
recorded execution. Python callers can supply the same map as `unpack_bindings=`.

Marshal can read a string-key dictionary literal assigned to a local name immediately before its
sole expansion in a simple call in the same statement block. For dictionaries that merge dynamic
mappings, `known_keywords` lists the names already visible in source. Capture just the unresolved
inner mappings to get a complete shape. A capture of the whole outer expansion remains supported.

```python
from inspect import signature
from marshal_core.review_python_calls import PythonCallShape, python_call_evidence

evidence = python_call_evidence(
    patch, signature(base_export), signature(head_export),
    [PythonCallShape(id="export-date", title="Export accepts date format",
                     positional_count=1, keywords=("date_format",))],
    base_revision=base_sha, head_revision=head_sha,
)
```

Use `checks-values` for tests that capture return values, output sequences or structured settings.
An expected-value entry declares an `id`, `title`, `expected` and the `base` and `head`
observations. An observed result uses `{"status":"observed","value":...}`. When the tested
application is still pending at a measured deadline, use `{"status":"timed_out","deadline_ms":700}`.
Optional `progress` records intermediate observations before the deadline. A timeout fails
an expected-result, expected-exception, or numeric-relation check. For an unavailable
observation, supply a status of `skipped`, `error`, or `not_applicable` with an `evidence` string.
By default, results use exact JSON value comparison. Array order and string whitespace are significant.
Object keys are compared in sorted order. Boolean, integer and decimal observations are distinct.
For failures, the report shows the first differing location as a JSON pointer and the values there.
In an ordered trace, the first pointer segment gives the zero-based step index.

Use `"select_items":{"path":"/kind","equals":"callback"}` when the root array contains
several types of events. Marshal compares the selected entries in order, including their
occurrence counts. Every entry needs the selector field. You can also use `item_fields` to
compare only particular fields of each selected entry. Differences identify their original
array positions. This works for expected-value checks, path-equivalence checks and independent
reports.

Use `"select_items_at":{"/response/events":{"path":"/kind","equals":"callback"}}`
to select entries inside a larger JSON result. The pointers must identify disjoint arrays.
Marshal compares their selected entries in order and checks the rest of the result with
the usual rules. Field-level comparison options can apply outside those arrays.

Set `"unordered": true` on an expected-value or path-equivalence check when both outputs
are arrays whose contract defines membership and occurrence counts. Marshal compares the root
array by item counts and reports missing and extra items. Nested array order and JSON types
remain significant. For independent `checks-value-runs` artifacts, the same expected items may
appear in different orders. A change to the comparison mode makes the definitions incomparable.

For structured values, set `"unordered_paths": ["/events/0/model_ids"]` to compare the named
nested array by item counts while preserving order everywhere else, including the event sequence.
Use JSON Pointer escaping (`~1` for slash and `~0` for tilde). Each pointer must identify an array
in the reference, and pointers must be distinct and disjoint. Use either `unordered_paths` or the
root-array `unordered` option. Independent reports normalize the declared arrays in expected values
before comparing check definitions.

Use `"allow_extra_fields_at": ["", "/response"]` for an additive JSON object contract.
The empty pointer selects the root. At each specified object, the observation must retain
every reference key and match its value under the check's comparison rules. Other objects
still compare exactly. The same rule works for a path-equivalence check, with the permission
applying to extra fields on the candidate side. Object rules can contain a declared unordered
array, and cannot target objects inside an unordered array.

Use `"null_equals_missing_at": ["/choice/logprobs"]` when a specific object field can be absent
or explicitly null. The reference parent must be an object. Values other than null still compare
normally, and absence is compared strictly at every unlisted field. This option also works for
path equivalence and independent reports. It cannot overlap an unordered array rule.

When correctness depends on two fields in the same output, provide a `relation` in place of
`expected`. For example, `"relation":{"left":"/free_slots","operator":"<=","right":"/total_slots"}`
checks pool accounting even when allocation sizes differ across executions. Both JSON pointers
must resolve to finite numbers. Missing fields, booleans, strings and raised exceptions fail the
contract. Setup failures remain unavailable. The rule works in independent value reports and
supports `<`, `<=`, `==`, `!=`, `>=` and `>`. Python callers can use `NumericRelationCheck`.

Either operand may be a sum. Give `{"sum":["/cached","/uncached"]}` to add named fields, or
`{"sum_array":"/items","item":"/count"}` to add a field in each array element. Omit `item` when
the array contains numbers directly. An empty array sums to zero. Every stated term must
resolve to a finite number, and repeating a named path adds that value again.

Add a selector to sum part of an array, for example
`{"sum_array":"/rounds","item":"/duration","where":{"path":"/phase","equals":"measured"}}`.
Every element must have the selector field. Only matching elements need the numeric field.
Zero matches sum to zero, and failures identify the relevant element by JSON pointer.

Use `{"count_array":"/items"}` for the array length or add `"distinct":true` to count
distinct JSON values. Add `"item":"/id"` to count by a field in each element. Every
element must have the selected field. Empty arrays count as zero. Compare the length
against the distinct count to require uniqueness. Distinct counts identify the first
repeated pair by JSON pointer.

Put a selector inside the count operand, for example
`{"count_array":"/events","where":{"path":"/kind","equals":"usage"}}`, to count matching records.
Compare that count with an expected count from the same output to detect missing or repeated
events. Unrelated records must still have the selector field. A count with no matches is zero.
If you also select an `item` field or use `distinct`, those checks apply to matching records.

Use `{"extreme":"max","array":"/samples","item":"/bytes"}` to check a peak against a limit.
Use `"min"` for the lowest value, and omit `item` when the array contains numbers directly.
Every selected member must be a finite number, and the array must be nonempty. The evidence
includes the JSON pointer of the first member that has the selected extreme.

Add `"for_each":"/pools"` inside a relation to check every element of an array. Operand pointers
then start at each element, including the pointers inside aggregate operands. A failure reports the first
failing element's JSON pointer. A missing collection or a value of another type fails the check.
An empty array satisfies the per-element relation.

Add `"where":{"path":"/kind","equals":"usage"}` to apply the per-element relation only to
matching records. The selector pointer is relative to each element and uses exact scalar
equality. Every element must have the selector field. Matching elements must satisfy the
numeric relation, including having both numeric operands present. A result with no matching
elements passes and reports zero matches.

Set `"compare_previous":true` on a relation with `for_each` to compare the current element's
left operand with the previous matching element's right operand. For example, use `"/sequence"`
for both operands and `">="` to check nondecreasing order across a stream. Fewer than two matches
produce no pairs. A failure identifies both array elements.

Add `"group_by":"/request_id"` with `compare_previous` to compare records within each group
when streams interleave. Matching elements must contain a scalar JSON group key. Each group
has its own predecessor, and a failure reports the original array positions.

When the tested operation raises, record
`{"status":"raised","exception_type":"ValueError","message":"optional text"}`.
For a check that expects an exception, provide `expected_exception` in place of `expected`.
For example, `"expected_exception":{"exception_type":"ValueError"}` checks just the type.
Include a message in the expectation only when its exact text is part of the contract.
Use `"cause_types":["ValueError","TypeError"]` to check the explicit cause chain, starting
with the cause of the raised exception and ending with the innermost cause. Record the
same field in each raised observation. In Python, follow `__cause__` for each link.
An empty array records that the exception has no explicit cause. If the contract specifies
a chain and a matching exception observation omits it, the check reports an observation error.
For path-equivalence checks, both raised observations must have the same type and supplied
message. A chain recorded on the reference side also becomes part of the comparison.
Use `status: "error"` for setup or harness failures that prevented an observation.
The same representation works in independent value reports.

For a scalar whose contract allows rounding, set a positive `absolute_tolerance` on that check.
Marshal applies it to two integers or two decimal values. The tolerance applies only to scalar numbers of the same type. Record the tolerance in both reports when using
`checks-value-runs`. A tolerance change makes the definitions incomparable.

For structured output, set `"absolute_tolerances_at":{"/metrics/latency":0.000001}` to allow
rounding at specific JSON pointers. Each pointer must identify a finite reference number. Other
fields compare exactly, and a number must retain its JSON type even at a tolerant path. These
rules work with expected values and reference/candidate paths. Use ordered arrays when
configuring tolerances for individual array positions.

Use `"relative_tolerances_at":{"/metrics/latency":0.000001}` when the allowed error should
scale with the reference magnitude. At a path with both rules, the bound is the larger of
the absolute tolerance and the relative tolerance multiplied by the absolute reference value.
A zero reference uses the absolute tolerance if one is declared.

```bash
python -m marshal_core.cli checks-values change.diff observations.json \
  --base-revision "$BASE_SHA" --head-revision "$HEAD_SHA" \
  --definition-sha256 "$TEST_DEFINITION_SHA" > evidence.json
```

Supply a digest for the shared probe definitions, inputs and environment. The report also binds
each comparison to its expected value. Python callers can construct `ValueCheck` objects and pass
them to `marshal_core.review_values.value_check_evidence`.

For two paths that should agree, give each revision a `reference` and `candidate` observation
and omit `expected`. Marshal checks agreement within each revision. A shared output change can
still pass when both paths agree on each side. For example, compare single-item and batch results
after projecting them to the same output shape.

```json
[{"id":"single-vs-batch","title":"Batch matches single-item output",
  "base":{"reference":{"status":"observed","value":[1]},"candidate":{"status":"observed","value":[1]}},
  "head":{"reference":{"status":"observed","value":[2]},"candidate":{"status":"observed","value":[3]}}}]
```

The same `checks-values` file can mix path comparisons with expected-value checks. Python callers
can use `EquivalenceCheck` and `PathObservations` from `marshal_core.review_values`.

Use `"item_fields":["/id","/payload/name"]` on an expected-value or path-equivalence check to
compare selected fields in each element of a root array. Every selected field must exist on both
sides. By default order matters, and the first difference reports its path in the original array.
With `"unordered":true`, each item's selected fields are compared together by count, so repeated
items and associations between fields still matter.

Use `"candidate_subset":true` when an observed result can contain only some of the expected or
reference items. It allows any order and permits an empty result. Each observed item consumes one
matching reference occurrence, so unexpected items and excess duplicates fail. You can combine
this option with `item_fields` to check IDs or other selected fields in partial results.

If separate jobs record base and head observations, use `checks-value-runs` to join them by check
ID. Each report is a JSON object with `revision` and `checks`. Each check has `id`, `title` and a
`definition_sha256` for the probe, inputs and environment from that run. It also has `expected`
and `observation`, or `paths` for a pair of `reference` and `candidate` observations.

```bash
python -m marshal_core.cli checks-value-runs change.diff \
  --base-report base-values.json --head-report head-values.json > evidence.json
```

Marshal marks changed check definitions and missing observations as incomparable. Record
`not_applicable` explicitly when the capability is absent. Python callers can use `ValueRun`
and `merge_value_runs` from `marshal_core.review_values`.

Use `checks-value-trials` when base and head jobs collect several repetitions independently.
Each input file is an array of value reports. Each report has a `trial_id` from the shared test
manifest in addition to its `revision` and `checks`. Files can arrive in any order. Marshal joins
reports by trial ID, joins checks within each trial, then applies the same repetition confirmation
policy as `checks-repeat`. Missing counterparts are shown in the evidence and do not count as
confirmations. Reusing a trial ID on one side is an input error.

```bash
python -m marshal_core.cli checks-value-trials change.diff \
  --base-reports base-trials.json --head-reports head-trials.json > evidence.json
```

The output can be supplied to `review-api --checks`. Python callers can use
`marshal_core.review_value_trials.merge_value_trial_runs`.

Use `checks-repeat` to combine independent paired check reports for the same patch and base
and head revisions. Each check needs at least two matching outcomes by default. Missing checks,
setup errors and skipped outcomes do not count toward confirmation. A different check definition
or a conflicting comparable outcome makes that check incomparable. A successful check after one
failed setup can still count when enough other independent trials agree.

```bash
python -m marshal_core.cli checks-repeat change.diff first.json second.json third.json > evidence.json
```

Each input is an original `CheckEvidence` report, such as output from `checks-junit`,
`checks-values`, or `checks-value-runs`. Keep one file per independently executed pair and pass
the resulting evidence to `review-api --checks`. The operation runs without an API key. Python
callers can use `marshal_core.review_check_repeats.merge_check_repetitions`.

For checks whose results depend on a test condition, supply `--conditions conditions.json` with
one label per report in command order. Define labels before executing the tests, using input
or setup conditions such as `"late-completion"` and `"immediate-completion"`. The confirmation
threshold and consistency checks apply within each condition. Each output ID is a JSON array
encoded as a string, with the condition first and the original check ID second. The report title
also includes the condition. Python callers can pass the same labels as `conditions=`.

When checks observe their own execution conditions, use `--recorded-conditions` in place of
`--conditions`. Supply an `allowed` map from each check ID to its predeclared input or setup conditions,
plus a `reports` array in report order. Each report maps check IDs to their independently recorded
`base` and `head` conditions. Use an input, branch selected before the result, or a harness event
independent of pass/fail. Missing, unknown, and mismatched labels are reported as incomparable with
a JSON null in the condition slot. They do not count toward confirmation of an aligned condition.
Python callers can pass a `RecordedConditions` instance as `recorded_conditions=`.

```json
{"allowed":{"queue-order":["before-submit","after-submit"]},"reports":[
  {"queue-order":{"base":"after-submit","head":"after-submit"}},
  {"queue-order":{"base":"after-submit","head":"after-submit"}}
]}
```

Use `plan-test-inputs` to select cases from an explicit JSON field-to-values map for an existing
functional test. It prioritizes uncovered individual values and then uncovered pairs within the
case limit. Field and value order breaks ties. The command runs locally without an API key.

```bash
python -m marshal_core.cli plan-test-inputs inputs.json --limit 6 > cases.json
```

Python callers can import `marshal_core.review_test_inputs.plan_test_inputs`. Pass its `cases`
to the same test definition on base and head and import their results with `checks-junit`.
The domain can contain up to 4096 distinct combinations by default. Adjust this bound with
`--max-combinations` or `max_combinations`.

Use `--isolate-nulls` or `isolate_nulls=True` to try each field's declared `null` while leaving the
other fields at their first values. These cases come after the first case and share the same case
limit. Put a representative value first for each field when using this option.

Use `--isolate-values targets.json` to try named boundary values such as zero or an empty
array. Supply a JSON map whose keys name input fields and whose arrays list values from those
fields' domains. For example, `{"batch":[[]],"count":[0]}` tries an empty batch and zero count
one at a time while keeping their peers from the first eligible case. Matching cases appear
after the first case, in target order. Excluded cases are skipped, and greedy coverage fills
the remaining budget. If used with `--isolate-nulls`, null isolation gets priority.
Use `isolate_values=` in Python.

Use `--exclude exclusions.json` to remove unsupported combinations before choosing cases. The
file contains an array of field-to-value objects. Each object matches only when all its fields
match. For example, `[{"mode":"stream","status":400}]` excludes that pairing while other modes
can still exercise status `400`. Use `exclude=` for Python callers. The first eligible case supplies
the peer values for null isolation, and null variants also honor the exclusions. The grid size
limit applies before exclusions; `candidate_combinations` counts the eligible combinations.

Use `--priority-groups groups.json` to focus on interactions whose fields are known to matter.
The file contains arrays of field names, such as `[["target_probability","draw","prior_rejection"]]`.
The planner first looks for untested individual values. It then favors new group combinations at
the minimum or maximum of every numeric field in the group, followed by other group combinations
and general pairs. Use `priority_groups=` in Python. Exclusions and the case limit still apply.

Use `--priority-cases cases.json` when particular values need to appear together, for example
`[{"training":false,"mode":"training"}]`. The planner keeps the first ordinary case, then tries
each listed combination in order before single-field isolation. It fills unspecified fields
with values as close to the first case as the exclusions allow, and skips excluded or already
covered targets. Values must be in the domain. In paired plans, targets apply to shared context
fields. Use `priority_cases=` in Python.

Use `--comparison-pairs comparisons.json` to test numeric fields close to a decision threshold.
The file contains pairs of field names, such as `[["minimum_tokens","maximum_tokens"]]`.
After the first case and unseen individual values, the planner favors the closest eligible values
on each side of equality and an equal pair when available. It then favors other unseen orderings
before group and pair coverage. Null and nonnumeric values remain available as ordinary inputs.
Use `comparison_pairs=` in Python. Exclusions apply before the nearest pairs are calculated.

Use `--numeric-boundaries thresholds.json` for fixed cutoffs such as `{"count":[26]}`.
The planner favors the closest eligible values below and above each cutoff and the exact value
when present in the domain. Without an integer range it selects only declared values.
Exclusions and the case limit still apply. This option also works with `plan-test-pairs` for shared context fields. Use
`numeric_boundaries=` in Python.

If the domain is sparse, also pass `--integer-boundary-ranges ranges.json` with explicit inclusive
ranges such as `{"count":[0,64]}`. The initial domain values for each listed field must be integers
within the range. For integer cutoffs the planner can add the cutoff and its immediate neighbors.
For fractional cutoffs it can add the integers immediately below and above. Generated values
remain within the declared range and count toward the same combination and execution limits.
Exclusions apply to generated values as well. Use `integer_boundary_ranges=` in Python.

The same ranges work with `--comparison-pairs`. A bounded field can gain neighbors of numeric
values originally supplied for its partner field. Declare a range for each field you want to
expand. The planner uses the original domain for anchors and applies the normal combination
limit to the expanded grid. This works for both individual and paired test plans.

Use `python-boundaries source.py PackageClass.method fields.json` to generate threshold hints from
a supplied Python function or method. The fields file maps plan field names to names, attribute
paths, literal string-key subscripts, literal-key `get()`, `pop()` or `getattr()` calls, or their
lengths, such as
`{"count":"n","batch_size":"len(items)","tokens":"usage.get('completion_tokens')"}`. This command
parses source without executing it. It recognizes literal comparisons, truthiness guards,
nonfinal operands in `or` fallbacks, length-related presence checks and constant indexing.
A zero hint from a fallback calls for a behavior check. It does not establish that the default is wrong. Pass its JSON output to `--numeric-boundaries`; the
planner still needs the test domain and any permitted integer ranges. Python callers can use
`marshal_core.review_python_boundaries.python_numeric_boundaries`.

For a cutoff provided by a second runtime value, bind both expressions and use
`python-boundaries --comparison-pairs`. Pass the resulting field pairs to
`plan-test-inputs --comparison-pairs` to prioritize nearby combinations. The extractor compares
the bound syntax directly, and skips operands rooted in formal parameters that were reassigned
or deleted in the function. Bind a derived local expression only when your harness can supply it
or account for how it is derived. Python callers can use `python_numeric_comparison_pairs`.

Use `python-boundaries --extrema-comparison-pairs` to also find bound numeric
peers in bare `min(...)` and `max(...)` calls. This mode accepts bindings for
simple sums, differences and nested extrema when your harness supplies their
values. Use the result with `plan-test-inputs --comparison-pairs` to sample either
side of the numeric crossover. Verify which operand governs actual behavior
by running the callable.

Use `python-boundaries --null-inputs` to read explicit `is None` checks, nullable annotations and
literal null defaults from a function or class. Supply the resulting field-to-`[null]` map to
`plan-test-inputs --isolate-values`. Include null in the input domain only for fields you intend
to test with it. The extractor reads declarations in the selected symbol and does not resolve
inherited annotations. Python callers can use `python_null_inputs`.

Use `python-boundaries --mapping-null-inputs` to propose explicit null for a bound
literal key checked with `key in mapping`, `key not in mapping`, or
`mapping.get(key, default)` with a non-null scalar or container default.
Bind a key with `mapping["key"]` or `mapping.get("key")`. The output can
prioritize a declared null in `plan-test-inputs --isolate-values`. Run the callable
to see whether it accepts or rejects null. Python callers can use
`python_mapping_null_inputs`.

Use `python-mapping-null-variants source.py function fields.json domain.json --limit 2`
to turn those hints into pairs. For each eligible field the reference omits the key,
the candidate supplies null, and all other fields share the same values. Declare null
in the domain for each field you want to test. The limit counts pairs across all fields.
The planner tries one context per field before adding further contexts.

Use `python-boundaries --falsy-inputs --input-domain domain.json` to select
declared falsy values for bound operands tested by a condition or an `or`
fallback. The hints preserve the input's JSON type, including `false`, zero,
empty text, empty containers and null. The field-to-values output fits
`plan-test-inputs --isolate-values`. Python callers can use `python_falsy_inputs`.

Use `python-boundaries --string-inputs` to discover string values from equality, inequality and
membership tests on literal lists, tuples and sets. Values are emitted in first-seen source
order. Keep targets present in the declared test domain and pass the map to
`plan-test-inputs --isolate-values` to test them with otherwise ordinary inputs. Python callers
can use `python_string_inputs`.

Use `python-boundaries head.py Class.method fields.json --guard-inputs base.py --input-domain domain.json`
to propose combinations where an `if` guard changes truth value. The guarded statements must
match uniquely in both sources. The checker works with bound truth values, `and`, `or`, `not`,
equality and identity with `None`, `True` or `False`. It chooses a row near the first declared
values for each direction of change. Pass the resulting JSON to `plan-test-inputs --priority-cases`.
These are test inputs. Run the actual callable to establish reachability and behavior. Python
callers can use `python_guard_inputs` from `marshal_core.review_python_guards`.

Use `--pack-priority-cases` with `--priority-cases` on `plan-test-inputs` or
`plan-test-pairs` to cover more compatible target combinations within the same
budget. The nominal input stays first. Each additional priority input covers
the most outstanding cases available at that step. Use exclusions for inputs
where one condition hides another.

After executing a plan, use `continue-test-inputs domain.json --priority-cases targets.json
--observations observed.json` to choose additional inputs. Each observation contains the
complete `input` and a `verified` array of zero-based target indices verified by that
execution. The command skips tried inputs and favors unresolved targets, breaking ties
by avoiding previously verified targets and then keeping nominal values. It reports
unverified targets and those with no untried eligible input. Planned cases only become
verified after execution.

Use `fixture-feedback change.diff fixtures.json` to produce that observation
file from paired value fixtures. Add `"verify":{"priority_case":0,"when":"head_pass"}`
to a fixture alongside its `check` for the output that would verify the target. Conditions include
`head_pass`, `base_pass`, `fixed`, `regression` and `newly_applicable_failure`.
Checks on the same input share a feedback row. A failed check leaves its target
unverified, and an input with only incomparable checks stays available for retry.
When some checks on an input complete and others report an error or skip, feedback
includes a `retry` list for targets with no completed check. Continuation can select
that input again for those targets. Its `retries` field identifies the requested
checks. The additional input limit applies to retries as well.
Include the completed retry as a new fixture row to retain earlier verified
targets and clear the retry request.

Use `--guard-path-inputs base.py` with the same domain to account for enclosing
`if` and `else` conditions. This can also find a guard whose body and own test
stay the same but whose enclosing conditions change. The planner can follow
preceding local assignments into the condition. Bind the source inputs and
recorded values used by those assignments. A bound zero-argument call represents
a recorded value. The planner evaluates no application code. Run the actual callable to check earlier
returns and other runtime dependencies. Python callers can use
`python_guard_path_inputs`.

Use `--changed-branch-inputs base.py` when the statements inside a branch change
and its enclosing conditions stay the same. The planner matches unique
`if`/ `else` paths and proposes a nearby declared input for each changed body.
Execute those inputs on both revisions to verify the resulting behavior.
Python callers can use `python_changed_branch_inputs`.

Use `--new-guard-pairs base.py` to plan two inputs for a new `if` path ending
in `return` or `raise`. The `candidate` takes the exit and the `reference`
bypasses it under the same enclosing conditions. The planner accounts for
earlier exits it can evaluate and chooses a nearby bypass. It can also
track a bound input through a simple filtering list comprehension, such as a
batch becoming empty after filtering. Verify the actual
callable, including any earlier exit or side effect outside the bound predicates.
Python callers can use `python_new_guard_pairs`.

Use `--assignment-inputs base.py` with the same domain to compare assigned values. This matches
unique named assignments directly in the selected function body. It handles nested conditional
expressions, finite arithmetic, and unshadowed `min` and `max`. It preserves the operand
values returned by `and` and `or`. Bind any external
symbolic values used by the expression to known domain values, for example an enum constant
to a one-element domain. Python callers can use `python_assignment_inputs`.

Use `--call-argument-inputs base.py` to plan examples for changed arguments.
It compares the same bound values and arithmetic as assignment planning. For
a unique call with matching argument slots, it prioritizes inputs that change
multiple slots together. It also matches single changed arguments using their
unchanged neighbors. It follows local assignments into later calls and
can combine values assigned by simple `if` and `else` paths when both paths
provide a value. Explicitly bound inputs take precedence over assignment
expansion. Use `--call-signatures signatures.json` to align positional
and keyword arguments using a known signature, for example
`{"adapter.send":["label","count"]}`. Supply signatures for callees whose listed
parameters can be passed either positionally or by keyword. Calls with expanded
arguments are skipped. Execute the real call site to check the callee's
behavior and the surrounding control flow. Python callers can use
`python_call_argument_inputs`.

Use `--mapping-access-inputs base.py` when a dictionary key changes between
required and optional. Bind the whole dictionary at the access site to a
field in the input domain. Include dictionaries with and without the key.
For a variable key, bind the key expression to a second field. The planner
matches indexing against `get`, and matches `pop` with and without a default.
An explicit null counts as present. Run the selected inputs on both revisions
to check the result or exception under the actual control flow. Python callers
can use `python_mapping_access_inputs`.

Use `--return-inputs base.py` to select declared inputs where corresponding
Python returns differ. The planner follows local assignments and uses
supported branch conditions to keep inputs that reach both returns. A field
can bind a recorded call result such as `self.lookup(request)` to a declared
value. This is useful when the return adds a fallback to an existing call
result. Verify selected inputs by executing both revisions. Python callers
can use `python_return_inputs`.

Use `plan-test-pairs` when two inputs should differ only in one field. The variants file is a JSON
object such as `{"field":"encoding","reference":"plain","candidate":"alias"}`. Both values must
be in the field's domain. Each pair uses the same values for every other field, and the planner
chooses contexts where both variants satisfy the exclusions. A limit of three pairs requires up
to six input executions per revision. The combination cap applies to the context grid.

```bash
python -m marshal_core.cli plan-test-pairs inputs.json variants.json --limit 3 > pairs.json
```

Python callers can use `marshal_core.review_test_inputs.plan_test_input_pairs`. Run both members
of each pair and send comparable outputs to `checks-values` as path-equivalence observations.

For a coordinated migration, provide `reference` and `candidate` as objects with the same field
names and omit `field`. For example, use
`{"reference":{"old_flag":true,"new_flag":false},"candidate":{"old_flag":false,"new_flag":true}}`.
Each object fixes those fields together. The planner varies the remaining fields and applies
exclusions to each complete input. Python callers can use `plan_test_input_variants`.
Both forms of `plan-test-pairs` accept `--isolate-values` for shared context fields.
The isolated context must be valid for both members of the pair. Use `--comparison-pairs` to
prioritize shared numeric values just below, at, and above equality. Declare both field names
from the shared context. Exclusions from either variant are applied before choosing the closest
values. Python callers can use the same pairs as `comparison_pairs=`.

To compare an omitted field with an explicit value, use object variants and pass
`--allow-omission`. With `{"reference":{},"candidate":{"limit":null}}`, the reference omits
`limit`, while the candidate includes it as null. Include each explicit value in the domain.
Both field sets together define the variant fields. An exclusion for a concrete value matches
only a variant that actually supplies that value. Python callers can pass `allow_omission=True`
to `plan_test_input_variants`.

Run `python-default-variants base.py head.py Class.method` to find changed scalar defaults
for parameters accepted by keyword in both revisions. Each entry includes a `variants` object
that compares omission with the explicit base default. Pass that object to
`plan-test-pairs --allow-omission` with the base value in the input domain. The extractor reads
literal defaults without importing the source. Execute both calls to check the effect on behavior.

The report contains raw candidates with triggers, observable effects and fixes, along with hashes of
the supplied inputs and per-lens status and token usage. The aggregation groups matching candidates
for triage. A quorum indicates agreement between perspectives. Use behavioral evidence or team
review to verify the claim. The command exits with status 2 when it returns partial results and
status 1 when the input or configuration is invalid. Oversize input is reported before a model call.
Cached input and reasoning token counts are included when the provider reports them.
When a provider reports a length limit, Marshal retains complete, validated entries from the
leading JSON findings array and marks the lens `partial_response` while it is degraded.
A malformed response with closing findings delimiters can also retain validated leading entries.
A successful recovery adds its validated findings and retains complete entries from the first
response. The degraded review exits with status 2 if recovery also fails or is unavailable.
When room remains in the input budget, output recovery sees those retained entries as context
so it can focus on distinct findings, including problems reported on the same line.
In a grouped review with impact prioritization and a total deadline, groups with verified
regressions that block startup or a workflow or cause data loss get first use of the shared
recovery attempt for both incomplete output and transient provider failures.
The call records its token usage.
Malformed provider completion envelopes, including JSON that exceeds the parser's
nesting limit, produce a degraded result and use the existing single recovery
attempt when enabled. Reported usage is retained even when the completion envelope
is invalid. The Python adapter requires a finite, positive per-request timeout.
Per-call `patch_location_checks` link finding keys to changed lines, context lines, or locations
outside the supplied head hunks. Findings stay available for review when their location is
outside the patch. These checks describe the input shown to the lens.

## Concept registry & plan gate

A Domain Pack can carry a **concept registry**: a tree of concept pages
(markdown with frontmatter — `concept_id`, `parent`, `importance`, `status`,
`depends_on`, `anchors`, `spec_refs`) that models the domain's load-bearing
ideas. Constitutional and high-importance concepts are anchored to real code
symbols, so their cost cannot be gamed. The Cowboy pack ships 32 such concepts
under `src/marshal_pack_cowboy/concepts/`.

**Onboard** a repo's HEAD into a registry with the dry-run → detect → report
flow (`onboard-estimate` / `onboard-detect` / `onboard-report`), then have a
human accept the drafted pages.

**Plan gate** — before implementing a plan, map it to concept `touches` and get
a neutral cost picture:

```bash
python -m marshal_core.cli plan-cost \
  --domain-pack cowboy \
  --concepts-dir src/marshal_pack_cowboy/concepts \
  --repo-root node=/path/to/node \
  --touches '[{"concept_id":"gas","op":"redefine"},
              {"concept_id":"cell-rent","op":"add","importance":"high","est_scope":"large"}]'
```

It returns `grounded_cost` (redefine, computed from the real tree — cannot be
gamed), `hinted_cost` (add, from the caller's scope hints — cross-check them),
`blast_radius` (concepts transitively affected), `impacted_repos`, and
`highest_tier_touched`. The verdict is always `cost-only`; the gate never tells
you whether to do the work.

A self-contained, offline visual browser for the tree lives at
`docs/concept-tree.html` (a node-link diagram colored by importance tier, with
each concept's `depends_on` chain and transitive blast radius). The `docs/`
directory is kept local and is not published to the remote — see
[Repository layout](#repository-layout).

## Deployment

Marshal has four deployable pieces. A minimal setup for a team is: run **one
brain service**, wire the **GitHub Action** into each managed repo, and have
reviewers install the **reviewer skills for their agent host** and register the **MCP server**
locally. Everything runs in shadow-safe mode — it records and reports, it never
blocks a merge directly.

### 1. The brain service

The brain is a FastAPI app (`marshal_core.adapters.api:app`). It exposes:

| Endpoint | Caller | Purpose |
|---|---|---|
| `POST /webhook` | GitHub PR webhook | Normalize a PR event and seed the job |
| `POST /plan` | the CI reporter | Return the invariants + run-commands for a change |
| `POST /results` | the CI reporter | Ingest structured results and return a shadow check-run |

Run it with uvicorn (the core install already includes both):

```bash
pip install -e .
MARSHAL_DB="sqlite:///$(pwd)/marshal.db" \
  uvicorn marshal_core.adapters.api:app --host 0.0.0.0 --port 8000
```

The knowledge-core tables are created automatically on startup. For a durable
store, point `MARSHAL_DB` at any SQLAlchemy URL (e.g.
`postgresql://user:pass@host/marshal`). Additive trace-schema migrations are
applied automatically. Run it behind your usual reverse proxy / process manager.

### Review evidence manifests

Review traces are opened before the multi-lens review and closed afterwards. The
close command records references rather than copying logs, so another reviewer
can reproduce the exact scope and distinguish a completed check from a missing
one:

```bash
run=$(python -m marshal_core.cli review-run-open \
  --change-ref <head-sha> --repo node --mode deep --host codex --model <model> \
  --expected-lenses-json '["correctness"]' \
  --expected-commands-json '["invariants"]' \
  --expected-external-scans-json '["almanax"]' \
  | jq -r .run_id)
python -m marshal_core.cli review-run-close --run-id "$run" --status degraded \
  --evidence-json '{
    "head_sha": "<head-sha>", "base_sha": "<base-sha>", "tree_sha": "<tree-sha>",
    "platform": "linux-x86_64", "worktree": "/tmp/review-worktree",
    "toolchain": "python3.12", "context_ref": "node@<head-sha>",
    "steps": {
      "closure": {"status": "complete"},
      "scout": {"status": "degraded", "reason": "agent stalled"},
      "prove": {"status": "complete"},
      "invariant": {"status": "complete"}
    },
    "lenses": {
      "expected": ["correctness"], "returned": [], "missing": ["correctness"]
    },
    "commands": [
      {"name": "invariants", "status": "not_run", "reason": "agent stalled"}
    ],
    "external_scans": [
      {"name": "almanax", "status": "unavailable", "reason": "quota reached"}
    ]
  }'
```

The manifest should include commit/tree identifiers, closure/scout/prove and
invariant statuses, expected/returned/missing lenses, command/test counts with
log references, and external-scan status. An external scan with
`status=complete` must provide an integer `findings` count. For
`unavailable`/`degraded` scans, omit `findings` (or use null): unavailable is
not the same as zero findings. Use `review-run-show` to compare two reports.
A closed run is terminal: its head SHA must match the run change_ref, and its evidence and findings cannot be overwritten afterwards. Complete manifests must contain exactly closure/scout/prove/invariant stages, a partitioned expected/returned/missing lens set, executable command metadata with a zero exit status, and at least one external-scan record.

Planned event context is persisted in the knowledge core, while the in-memory
cache is only a fast path. `/plan` and `/results` can therefore use different
workers or survive a process restart when they share the same database. Use a
transactional shared database for multi-worker deployments; SQLite remains
best suited to a single brain process.

> ⚠️ **Do not expose the brain to the public internet.** The service currently
> has **no authentication**: `/webhook` does not verify GitHub's
> `X-Hub-Signature-256` webhook signature, and `/plan` / `/results` accept any
> caller. Because the CI reporter executes the commands the brain returns,
> anyone who can reach (or impersonate) the brain can run arbitrary commands on
> your CI runners. Deploy it only on a trusted internal network, reachable
> exclusively by your GitHub webhook forwarder and your own CI, until
> authentication lands.

### 2. The GitHub Action (managed repos)

The repository ships a composite action that lets a managed repo pull its
applicable invariants from the brain in CI and report results back. Add it to
the repo's workflow:

```yaml
jobs:
  marshal:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: shawhanken/marshal@main
        with:
          brain-url: https://marshal.example.com   # your brain service
          repo: node                                # this repo's id in the Domain Pack
```

- `base-ref` is optional; when omitted the action derives the diff base from the
  triggering event (`pull_request`: the PR's base SHA, `push`: the `before` SHA,
  `merge_group`: the queue's base SHA) and fetches it if the checkout is
  shallow. If no base can be determined (e.g. the first push of a new branch),
  the action fails loudly instead of reporting an empty diff.
- The action computes the changed paths with a NUL-safe transport, so filenames containing commas are preserved. It also forwards canonical PR labels to the plan request. GitHub's files API is capped at 3,000 entries; a PR whose complete file list cannot be proven is rejected rather than planned with a partial scope. The action then runs the bundled reporter, which
  `POST`s to `{brain-url}/plan` and `{brain-url}/results`. Plans must declare a
  supported `executor_kind`; unknown or missing kinds are reported as `not_run`
  instead of passing on exit code alone. Each command has a 600-second limit and
  each reporter run has a 3600-second total limit. The reporter uses only
  the Python standard library, so the runner needs **Python 3 and network access
  to `brain-url`** — nothing to install.
- It is shadow-safe: the returned check-run is informational and never blocks.

### 3. Reviewer skills (Claude Code + Codex CLI)

Marshal ships three shared reviewer workflows plus a Codex-native PR sweep:

| Workflow | Claude Code | Codex CLI |
|---|---|---|
| Merge gate / ratchet | `/marshal` | `$marshal` |
| Repository onboarding | `/onboard` | `$onboard` |
| Neutral plan cost | `/plan-cost` | `$plan-cost` |
| Cross-repo PR deep-review sweep | Existing user-managed skill remains unchanged | `$marshal-pr-sweep` |

Install every bundled workflow for each host (three Claude workflows and four
Codex workflows):

```bash
python -m marshal_core.cli setup
```

Run `setup` from a Marshal source checkout installed with the editable-install
command in [Install](#install). The repository intentionally does not publish a
wheel/plugin containing these top-level skill assets.

`setup` links the Claude-specific sources under `.claude/skills/` into
`~/.claude/skills/` and the Codex-specific sources under `.agents/skills/` into
`~/.agents/skills/`. Concurrent setup processes are serialized. Each skill
destination is handled independently: a Codex conflict does not block safe Claude
links (or vice versa), and the command returns non-zero with per-destination
`conflicts` while preserving every safe installation. It also checks that the
Python imports and `zizmor` are available.

Existing symlinks to this checkout are reused. Live links to the same bundled skill
in an older recognizable Marshal checkout are migrated atomically. Real
directories/files, broken links, and links owned by another installation are
reported as conflicts and are never overwritten.

To install only one host:

```bash
python -m marshal_core.cli setup --host claude
python -m marshal_core.cli setup --host codex
```

Claude Code continues to use slash-form skill commands. In Codex, type `$` to
mention a skill explicitly, or use `/skills` to browse the installed skills.
When Codex runs a multi-lens review, it uses Codex subagents when that capability
is available; the Claude workflow remains unchanged.

The Codex-only `$marshal-pr-sweep` discovers open Cowboy PRs whose current head
has not received a Marshal deep review, applies CI/draft/CIP-10 filters, and runs
a bounded sequential batch. Its SHA markers are scoped to the authenticated
GitHub user, so an existing Claude sweep using the same account shares progress
without sharing files or logs. The existing `~/.claude/skills/marshal-pr-sweep`
installation is never read, replaced, or migrated by `setup`.

For an interactive run, invoke `$marshal-pr-sweep`. For cron, use the installed
Codex launcher:

```bash
MAX_PER_RUN=auto ~/.agents/skills/marshal-pr-sweep/scripts/run_sweep.sh
```

The launcher uses `codex exec`, `workspace-write`, explicit network access, and
`approval_policy=never`; it never enables `--yolo`. Its default writable workspace
is the dedicated `~/.local/state/marshal-pr-sweep/workspace/`, not the parent that
may contain sibling repositories. PR content is treated as untrusted data, and
Marshal itself remains read-only reference material. Logs go to
`~/.local/state/marshal-pr-sweep/`. If invariant checkouts require writes blocked
by protected Git metadata, the run degrades safely. Only on an isolated trusted
runner, opt in explicitly with `SANDBOX_MODE=danger-full-access`. Codex App
scheduled tasks can instead use: `Use $marshal-pr-sweep to run one scheduled
sweep cycle.`

### 4. The plan-gate MCP server

The plan gate is also exposed as an MCP tool (`marshal_plan_review`) so any agent
can run it. It is a stdio server — no separate service to host; the MCP client
spawns it on demand. The client and server must be on the same host (the tool
reads `concepts_dir` / `repo_roots` from the local filesystem).

Install the extra, then register the server:

```bash
pip install -e ".[mcp]"
```

**Claude Code** (user scope — works from any directory):

```bash
claude mcp add -s user marshal-plan-gate \
  /path/to/marshal/.venv/bin/python -- -m marshal_core.mcp_server
```

Verify with `claude mcp list` (`marshal-plan-gate … ✔ Connected`).

> A project-root `.mcp.json` also works, but it only loads when Claude Code is
> launched from that directory and needs a first-run approval — `claude mcp add
> -s user` avoids both.

**Codex CLI** (user scope, works from any directory):

```bash
codex mcp add marshal-plan-gate -- \
  /path/to/marshal/.venv/bin/python -m marshal_core.mcp_server
```

Verify with `codex mcp list`; inside the Codex TUI, use `/mcp`. The equivalent
manual entry in `~/.codex/config.toml` is:

```toml
[mcp_servers.marshal-plan-gate]
command = "/path/to/marshal/.venv/bin/python"
args = ["-m", "marshal_core.mcp_server"]
```

Opencode can use the same command and args in its `opencode.json` MCP section.

The calling agent maps a plan to concept `touches`; the tool runs the
deterministic `plan-cost` computation and returns the same neutral cost picture
described above (verdict always `cost-only`).

### 5. The dashboard (review queue + health + worker)

The brain service also serves a self-contained web dashboard at `/`:

- **Review Queue** — open PRs across the bound repos (`$MARSHAL_REPOS`, default
  `cowboyinc/{node,cbfs,cbss,cbqs,cowboy-protocol,gateway,cowboy,runner,store-admin,wallet}`
  + `shawhanken/marshal`), newest-first, each tagged eligible / on-hold (merge
  conflict, CI failing or pending, already-reviewed, CIP-10). "Already-reviewed"
  mirrors the `marshal-pr-sweep` marker (`<!-- marshal-deep sha=… -->`). Eligible
  PRs get **re-review** (mechanical) and **deep review** buttons; filter/group by repo.
- **Health** — gate-output metrics, verdicts-over-time, escape ratchet and
  invariant coverage, with plain-language help. The **Invariants** page carries a
  **Catalog reconcile** card: one click checks (and optionally seeds) the catalog
  invariants the demand-driven DB registry is missing, and lists per-repo coverage
  gaps — the same flow as `reconcile-invariants` / `POST /api/reconcile`.
- **Worker status** — a header pill showing whether a job worker is running
  (`down` / `idle` / `busy · <job> · <elapsed>`) and the queue depth.

It adds these endpoints alongside the brain's (`POST/GET /api/jobs` sit behind an
optional token):

| Endpoint | Purpose |
|---|---|
| `GET /` | the single-page app |
| `GET /api/inbox` | the repo-first open-PR queue (needs `GITHUB_TOKEN`) |
| `GET /api/health` | metrics + escape/invariant breakdowns |
| `GET /api/worker` | worker liveness (down/idle/busy) + queue depth |
| `GET /api/runs/{id}`, `GET /api/escapes` | a gate run's evidence / escape breakdown |
| `GET /api/invariants` | the invariant registry, flattened for the Invariants page |
| `POST /api/reconcile` | reconcile the DB registry against the pack catalog (`{apply?}`); returns counts, the missing-id plan, and coverage gaps |

**Start the server** (the same app as the brain service; `GITHUB_TOKEN` powers the
PR queue):

```bash
MARSHAL_DB="sqlite:///$(pwd)/marshal.db" \
  GITHUB_TOKEN="$(gh auth token)" \
  uvicorn marshal_core.adapters.api:app --port 8790
# then open http://127.0.0.1:8790
```

**Start a worker.** The re-review / deep-review buttons enqueue jobs that a worker
must process — without one they stay `pending` (the pill shows **worker down**).
Run a worker in a second process against the same DB:

```bash
# mechanical re-review only:
MARSHAL_DB="sqlite:///$(pwd)/marshal.db" python -m marshal_core.worker

# deep-capable (headless `claude -p` runs a full /marshal review per job):
MARSHAL_DB="sqlite:///$(pwd)/marshal.db" bash scripts/run_deep_worker.sh
```

`run_deep_worker.sh` grants a **scoped `--allowedTools`** list (not
`--dangerously-skip-permissions`) so the headless review can run its tools and
write the verdict, and points `CARGO_TARGET_DIR` at a persistent, **isolated**
shared target so a repo's cargo/proptest invariants build incrementally instead of
cold-compiling in every throwaway worktree — pre-warm it once for a large repo
(`CARGO_TARGET_DIR=~/.marshal/cargo-target cargo test --workspace --no-run`). A
deep review runs `claude` with broad tool access inside a throwaway checkout, so
treat its verdicts as advisory.

Set `MARSHAL_JOB_TOKEN` to require an `X-Marshal-Token` header on `POST /api/jobs`;
the dashboard's own buttons are same-origin and unauthenticated, so keep the server
on localhost / behind auth if you leave the token unset.

## Configuration

| Environment variable | Default | Description |
|---|---|---|
| `MARSHAL_HOME` | The current source-repo root | Where `.claude/skills`, `.agents/skills`, and the default database are located |
| `MARSHAL_DB` | `sqlite:///$MARSHAL_HOME/marshal.db` | The SQLAlchemy database URL — used by both the CLI and the brain service |
| `GITHUB_TOKEN` | _(unset)_ | Powers the dashboard's open-PR queue and the worker's PR-identity backfill |
| `MARSHAL_REPOS` | `cowboyinc/{node,cbfs,cbss,cbqs,cowboy-protocol,gateway,cowboy,runner,store-admin,wallet}`, `shawhanken/marshal` | Comma-separated `org/repo` list the Review Queue watches |
| `MARSHAL_JOB_TOKEN` | _(unset)_ | If set, `POST/GET /api/jobs` and `POST /api/reconcile` require an `X-Marshal-Token` header |
| `MARSHAL_CLAUDE_ALLOWED_TOOLS` | _(unset)_ | Scoped tool allowlist passed to headless `claude -p` for deep reviews |
| `MARSHAL_CLAUDE_PERMISSION_MODE` | _(unset)_ | Optional `--permission-mode` for the deep-review `claude -p` |
| `CARGO_TARGET_DIR` | `~/.marshal/cargo-target` (in `run_deep_worker.sh`) | Shared cargo target so invariant builds are incremental, not cold |
| `MARSHAL_DEEP_TIMEOUT_S` | `1800` (`3600` in `run_deep_worker.sh`) | Hard timeout per deep review |

`ci-scan` requires `zizmor`. Installing `.[ci]` is recommended; when it is
absent, the command returns non-zero and emits `degraded: true`, pushing the
gate above it into manual judgment so nothing passes falsely.

## Repository layout

| Path | Contents |
|---|---|
| `src/marshal_core/` | Domain-agnostic core: CLI, contracts, knowledge core, review aggregation, GitHub adapter, orchestrator, invariant gate, reporter |
| `src/marshal_core/adapters/api.py` | The brain: FastAPI app (`/webhook`, `/plan`, `/results`) + the dashboard (`/`, `/api/*`) |
| `src/marshal_core/adapters/static/index.html` | The self-contained dashboard single-page app |
| `src/marshal_core/worker.py` | The review-job worker (mechanical re-review + headless-`claude` deep review) |
| `scripts/run_deep_worker.sh` | Launches a deep-capable worker (scoped tool allowlist + shared cargo target) |
| `src/marshal_core/executor/reporter.py` | The CI reporter the GitHub Action runs |
| `src/marshal_core/mcp_server.py` | The plan-gate MCP server exposing the `marshal_plan_review` tool |
| `src/marshal_pack_cowboy/` | The Cowboy Domain Pack: risk-classification rules, invariant catalog, spec resolution, CI-security checks |
| `src/marshal_pack_cowboy/concepts/` | The Cowboy concept registry: 32 concept pages (constitutional/high anchored to code) plus a spec-vs-code drift board |
| `.claude/skills/` | Claude Code workflows: `/marshal`, `/onboard`, and `/plan-cost` |
| `.agents/skills/` | Codex-native workflows: `$marshal`, `$onboard`, and `$plan-cost` |
| `marshal.db` | The default SQLite knowledge core |
| `action.yml` | The GitHub composite action used by managed repos |
| `docs/` | Local-only working docs (methodology, architecture, plans, and the concept-tree browser) — **gitignored, not published to the remote** |
| `tests/` | Tests for the CLI, Domain Pack, knowledge core, gate, reporter, CI security, etc. |

## Development

```bash
pip install -e ".[dev,ci]"
pytest -q
ruff check src tests
```

The `docs/` directory holds fuller methodology, architecture, and
implementation notes; it is kept local (gitignored) rather than published.

## License

Marshal is source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE).
Noncommercial use — personal, research, educational, and nonprofit — is free.

**Any commercial use requires a separate commercial license.** To obtain
commercial authorization, contact <shawhanken@gmail.com>.
