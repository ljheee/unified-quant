# Research Chain Orchestrator

> Current behavior reference. Last checked: `2026-11-29` for request v12 and shared-kernel paper execution v4 against the uncommitted worktree based on HEAD `604f8e8e4aa3a7c3ef2dbf92a9efd976e828139a`. Earlier paths retain their recorded verification; unverified items are marked `UNKNOWN`.

## Responsibilities and Boundaries

The Research Chain is the top-level governed orchestrator: it validates a reviewed request, resolves every declared input through the owning layer's store, runs the stages in the reviewed order, and reconciles the result. It is **not** a computation engine — it invokes `FactorStore`, dataset writers, the Qlib exporter, the trainers, the portfolio builder, the backtest engine and the paper execution stage through their own APIs, and it never bypasses a manifest, a quality decision, or an accepted reader.

It does **not** own any of those layers and does not create or sign quality decisions (it only looks up and verifies reviewed decisions). Prediction scores can be supplied externally or inferred from the model artifact trained by the run.

## Authoritative Sources

| Fact | Authoritative path |
| --- | --- |
| CLI contract and exit codes | `src/uq/research_chain/cli.py:74` `uq_research_run`, `_EXIT_CODES` at `src/uq/research_chain/cli.py:52` |
| Stage orders per contract version | `src/uq/contracts/model_layer.py:108` `RESEARCH_STAGE_ORDER_V1`, `:113` `RESEARCH_STAGE_ORDER_V3` |
| Request resolution and store protocol | `src/uq/research_chain/resolver.py:127` `ResearchChainRequestResolver.resolve` |
| Stage-plan review verification | `src/uq/research_chain/contracts.py:295` `research_request_schema_name`, `verify_stage_plan_review` |
| Run/state/result ledger | `src/uq/research_chain/resolver.py:425` `FileResearchRunStore` |
| Stage adapters and cross-stage hand-offs | `src/uq/research_chain/adapters.py`, `src/uq/execution/stage_adapter.py:61` |
| Read-side stores for chain-bound families | `src/uq/research_chain/owning_contracts.py` |
| PIT membership filtering of factor frames | `src/uq/research_chain/membership_input.py:47` `verify_request_input_sets`, `:142` `filtered_factor_frame` |
| Stage-plan trust anchors | `config/research-stage-plan-review-anchor.v1.json`, `config/research-stage-plan-review-anchor.v3.json`, `config/research-stage-plan-review-anchor.v4.json`, `config/research-stage-plan-review-anchor.v5.json`, `config/research-stage-plan-review-anchor.v6.json` |
| Signed stage-plan builder for reviews | `scripts/sign_stage_plan_review.py` |

Stage order for v1/v2 is `resolve_request → factor_computation → dataset_preparation → qlib_export → model_training → prediction_publication → portfolio_construction → backtest_execution → result_reconciliation`. v3–v12 insert `paper_execution` before `result_reconciliation`; v3/v4 are refused at runtime while v5–v12 are executable. V6 adds `sample_construction_binding` without changing the stage order. V7 requires `model_definition_template.v2` with `algorithm=qlib_lightgbm`, `serializer_version=joblib-v1` plus `portfolio_definition_template.v2`. V8 routes portfolio template v3. V9/v10 select the v2 paper chain, with v10 adding the signed `selection_credential_binding`. V11 selects the v3 domestic-individual tax paper stores and v5 backtest. V12 retains those inputs and selects `paper_execution_template_v5`, `PaperExecutionKernelV4StageAdapter` and the four paper v4 stores. The stage order and reviewed v6 stage-plan digest remain unchanged because this is an implementation upgrade through existing paper and reconciliation stages. The existing `feature_preprocessing_binding` may point to `feature_preprocessing.v2`; the dataset stage then replays its governed exposure transform.

## Primary Runtime Paths

Entry point is the console script `uq-research-run` (`uq.research_chain.cli:uq_research_run`), with `--mode dry-run` and `--mode execute`.

**dry-run** validates the request against its schema, verifies the signed stage-plan review, matches `stage_plan_sha256` to the contract version's expected digest, recomputes the request identity, and publishes a request manifest plus a `stage=00` state manifest. It does **not** read any bound store, so a green dry-run is not evidence that execute can run.

**execute** requires one quality-review source: `--quality-decisions-json` or `--decision-provider-json`. An external provider does not require an empty static-decision file. `--scores-json` is optional and, when omitted, scores come from the model artifact this run trained. v5–v12 additionally require `--membership-root` and `--market-dataset-root` together, plus `--paper-risk-documents-json`; all folds are preflighted before the first attempt can publish. v10–v12 also require `--selection-store`, containing the independently signed selection result for the exact request dataset generation. V11/v12 additionally require `--paper-tax-review-json`. V9–v12 require an ordered, nonoverlapping train/validation/test split. Their paper window begins at the test split and ends at the next governed execution session; every earlier session in that window is a decision date. An external scores document must cover exactly those dates. Other versions default to the dataset's governed test-split sessions; training and validation dates are not backtested. The runner then:

1. validates the plan (`_validate_plan`), refusing contract versions 3/4 and verifying the stage-plan review for v2–v12; v10–v12 read the signed selection credential before publishing any stage and check the owning dataset plus actual model definition before fitting;
2. publishes the request and resolution state;
3. **resumes** from stages already recorded `passed` (`src/uq/research_chain/runner.py:992` `_resume_from_passed_stages`), folding each stage's output bindings into the plan so a failure anywhere is retryable without hand-moving directories;
4. passes the verified export-stage manifest and snapshot directly to model training on a fresh run, avoiding repeated exporter scans; after a resume it checks the export manifest, signed report, inventory and sizes. `ModelStageAdapter` reuses the owner-verified frame from `DatasetWriter.read`; the trainer hashes every export file, then uses Qlib `StaticDataLoader` on that frame. Fresh-run prediction uses the same verified frame for requested dates and reuses the trainer's completed export-content check, avoiding a redundant second hash pass; resumed and standalone inference retain strict export hashing and the `.bin` `QlibDataLoader` fallback when no verified frame is supplied. Final result reconciliation still performs a strict content read. The model-stage hand-off (`model_training` → `model_run`/`model_artifact`) is re-hydrated from published manifests on resume;
5. runs the remaining stages through the owning adapters, then reconciles the result and publishes a result manifest. For v10–v12, reconciliation reads the signed credential, dataset, model run and artifact again, checking the run's dataset and definition generations against the selected parameters before result publication.

For an already-published Qlib export the export adapter can recompute its exact
identity from the current input without writing staging bins, then strictly
read the matching export before building the receipt. Final reconciliation
still strictly reads the export. During paper-stage reconciliation each paper
store builds a context-local generation-path index once, then rescans the
inventory at the end; a changed inventory fails the reconciliation. Every
individual manifest, quality report and payload is still read and verified.

`PaperV4StageAdapter.run` publishes an ordered continuous v2 paper chain
through the four reviewed v2 owning stores in direct synthetic tests. It
requires every governed decision session before the final execution session,
checks the window-level event, fact, bar, calendar and suspension bindings
before the first publication, then restores the prior closed action book for
each next session. Request v9 selects this adapter and resolves its complete
paper-window market, event, calendar and execution-facts bindings before stage
execution; v5–v8 continue to select the v1 adapter. v9 static review documents
must name each paper decision by its exact `*_v2` binding type. Contract,
dry-run, owning-input, CLI wiring and direct stage/read-back tests pass. A
synthetic v9 runner execute traverses governed daily factors, PIT members,
sample construction, actual Qlib LightGBM fitting and prediction, v4 backtest,
v2 paper publication, and result reconciliation through the owning stores.
The same synthetic chain also passes the `uq_research_run` execute entry with
an external test-key decision-provider command, observed checkout fingerprints,
the real resolver, and a reviewed risk policy (`tests/test_research_v9_full_execute.py`).
Historical-input execution and independent production quality authorization
remain unverified.
V11 selects paper template v4 and the v3 owning stores. Its resolver reads the
issuer review, complete v6/v7 event panel, paper bars, calendar and execution
facts before publication; the v5 backtest config must bind the same window,
bar set, action panel, action calendar, tax review, account model and facts.
The backtest stage reads those paper bars through `MarketDatasetPublisher`
and supplies the issuer review to `BacktestEngine`. Static review documents
must carry exact `*_v3` paper decisions. Direct synthetic stage and owning-store
tests cover five continuous sessions; request v11 schema, dry-run, preflight,
CLI required-input gates and v5 input reads have separate synthetic tests.
A full synthetic v11 CLI execute now covers the signed LightGBM selection,
external test quality decisions, v5 backtest, v3 paper publication and result
read-back (`tests/test_research_v11_full_execute.py`). Historical-input execution
remains unverified.

V12 uses the same governed market, issuer-review, execution-facts and v5
backtest lineage as v11, but replaces the legacy all-or-none paper stage with
`PaperExecutionKernelV4StageAdapter`. The resolver performs the same complete
window checks; the CLI requires exact `execution_config_v4`, `order_plan_v4`,
`execution_result_v4` and `paper_portfolio_state_v4` quality decisions. The v5
reconciliation route selects `--paper-execution-version 4`. Schema, dry-run,
direct continuous publication, exact replay, preflight and reconciliation have
synthetic coverage. A real 244-decision test-key run is recorded in
`docs/trading-grade-progress.md`; it is not a full CLI/batch execution or
independent production approval.

Cancellation/failure writes a failed state on the way out, which is what makes resume possible.

## Multiple Implementations / Entry Points

- **Walk-forward batch entry.** `scripts/run_walk_forward.py` prepares a protocol
  from a governed calendar and executes a batch of already-reviewed requests
  through this same CLI implementation, with external scores disabled. The
  adapter checks exact fold splits and read-back lineage and reads completed
  results before attempting a retry. For v9–v11 it reads each fold's paper market,
  action, calendar and execution facts before the first fold runs, and checks
  that the complete paper session sequence equals that fold's test dates plus
  its next execution date. V10–v12 also verify every fold's selection credential,
  and v11/v12 read each fold's issuer tax review and v5 backtest binding before
  the first fold publishes. It neither changes the single-request
  contracts nor stitches independent backtest capital. See
  [training-evaluation.md](training-evaluation.md) for preflight, evidence and
  remaining continuous-portfolio limitations.

- **Contract versions 1–12** select different schemas and governed inputs. `contract_version` 3 and 4 are intentionally not executable (`research request v3/v4 paper-execution runtime is not enabled`). v5–v8 retain the v1 paper route; v9/v10 route v2 paper; v11 routes v3 tax-aware paper; v12 routes shared-kernel paper v4. V6 adds sample construction, v7 selects the Qlib LightGBM model-definition template, v8 adds portfolio-definition template v3 with risk-parity, industry-neutral and cap routes, and v10–v12 require the signed selection credential. V7–v12 reuse the v6 stage-plan digest and signed activation because no stage was added or reordered. Risk-parity requests resolve the immutable return generation, recheck its calendar and identity, and require sufficient pre-window history. Industry-aware requests resolve the execution-facts generation through the reviewed backtest config and enforce session-open visibility. A v2 preprocessing manifest is resolved through `FactorExposureStore` before stage execution, then re-read and transformed again during dataset preparation.
- **Decision providers.** The runner resolves quality decisions through a pluggable `QualityDecisionProvider` (`src/uq/research_chain/cli.py` mapping or command provider, or a JSON document). The mapping provider uses the resolver's exact `binding_type` when one is supplied; output-family fallback is allowed only for that family's default binding. Thus a `feature_preprocessing.v2` decision must be keyed as `feature_preprocessing_v2`, and cannot accidentally fall back to a v1 decision. Implementations never sign; they return an immutable owning-layer decision for verification.
- **Membership filtering.** v5–v11 dataset preparation filters factors by *that day's* visible index members; a missing membership store is a hard error rather than a silent fall back to the unfiltered partition (`src/uq/research_chain/membership_input.py`).
- **Window-level universe anchor.** A v6 request binds one `universe_snapshot`, while PIT membership is published in monthly tiles. For a window spanning several tiles, `scripts/publish_universe_union.py` publishes the union of every visible snapshot and declares `semantics=window_level_union_not_daily_pit`. In v6 the snapshot is an **identity anchor**; the authoritative per-day member rule remains `index_membership_binding`, applied by `filtered_factor_frame`.
- **Paper market inputs.** `MarketDatasetPublisher` supplies the governed trading calendar for the research window; a window not covered by a calendar snapshot fails closed rather than being widened.

## State and Data Contracts

Layout under `$DATA_ROOT`:

```text
research_runs/requests/request=<generation>/run=<run_id>/manifest.json
research_runs/states/request=<generation>/run=<run_id>/stage=NN/manifest.json
research_runs/results/request=<generation>/run=<run_id>/result=<generation>/manifest.json
```

State and result manifests are content-addressed with `generation_id` and `manifest_digest_sha256`. A same-run/same-stage state write is allowed to rewrite with an identical digest (idempotent retry) and replaces the ledger otherwise; content-addressed artifacts are never rewritten, because artifact publication is the only moment content consistency can be checked.

## Dataset-stage missing-data policy (`missing_policy`)

Three mutually exclusive values, guarding three different defects. They are separate
because a null *feature* and a null *label* are not the same fact: a feature can be
undefined by definition (`close_location_1d` when `high == low`, i.e. a limit-locked
session; a 20-session warm-up), while a label is undefined because the forward price does
not exist. scikit-learn draws the same line inside one call — `ensure_all_finite` governs X
only and its docstring states it "does not influence whether y can have np.inf, np.nan,
pd.NA values", while `_assert_all_finite(y)` is unconditional. Qlib separates them too:
`DropnaLabel` is a distinct processor and `is_for_infer()` is `False` for it, `True` for
`DropnaProcessor(fields_group="feature")` — a row can be untrainable and still scoreable.

| Value | Removes | Post-merge null check |
| --- | --- | --- |
| `fail_closed` | nothing | any null in features or label → refuse |
| `drop_incomplete_rows` | rows with a null **feature** | any surviving **label** null → refuse |
| `drop_unlabeled_rows` | rows with a null **label** (plus feature nulls) | none — it drops them |

Dropping happens **before** the preprocessing transform, not after the label merge:
`DatasetWriter` requires the published frame and the preprocessing output to carry the
same rows and re-derives `output_frame_sha256` from the dataset frame on both publish and
read. A null label is only knowable after the factor/label join, so v6 requests bind a
separate `sample_construction.v1` artifact. Its selected frame is the preprocessing input;
preprocessing itself remains label-agnostic and stateless. v5 requests retain their legacy
stage-local path, but cannot acquire sample-construction semantics without a new request
version.

**Two shapes of a missing label, and why both must be dropped.** A label that is *present
but null* leaves a row in `label_frame` that `unlabeled_keys` can name. A label whose key is
*absent* leaves no row at all, so no value test can see it — yet a left join turns it into a
NaN that would reach the published dataset. The sibling policies caught both shapes because
they assert on the merged frame; this one caught only the first, because the check was
frame-local. `drop_unlabelled_factor_rows` now compares key sets with `pandas`
`indicator=True` and treats `left_only` the same as null, reporting `null_labels` and
`absent_keys` separately. No `validate=` value detects this — those guard key *uniqueness*.

## Constraints, Failures, and Compatibility

- **Observed execution provenance.** CLI `execute` now checks that
  `--project-root` is the executing checkout and verifies both request environment
  digests against actual files before calling the runner. Generate the digests
  with `scripts/research_environment.py --project-root .` before signing a new
  request. `source_tree_sha256_v1` hashes sorted paths, sizes and SHA256 values
  for Python sources under `src/uq`, Python/shell scripts under `scripts`,
  JSON/YAML configuration under `config`, and `pyproject.toml`; `uv.lock` has a
  separate digest. Uncommitted runtime changes are covered; docs, evidence, data
  and caches are excluded. HEAD, Python/platform and installed package versions
  are archived as observations, without asserting installed packages conform to
  the lock. Source/lock symlinks inside the root are refused. All-zero legacy
  requests remain readable and usable for dry-run, but CLI execution requires a
  newly bound request. Direct runner APIs retain explicitly injected identities
  for isolated test/embedding callers; only the CLI performs this local checkout
  measurement (`provenance.py`, `tests/test_training_provenance.py`).
- **Owning-store paths.** Stores in `research_chain/owning_contracts.py` reject
  symlinks in every path component beneath the configured store root on reads
  and writes. The store root itself may be spelled through a symlink; family,
  generation, artifact, lock, staging and quality-report paths remain guarded.
- **Independent timing receipt.** On return or a Python exception, a CLI runner
  invocation publishes a unique
  `research_runs/telemetry/request=<id>/run=<id>/attempt=<uuid>.json`, including
  observed environment, data-root locator, monotonic total/stage durations,
  success/failure and a checksum. Failures retain completed measurements and the
  exception type; resumed stages are `reused` with no invented execution time.
  Telemetry does not enter any request/state/result identity. It measures coarse
  runner stages and, within a fresh Qlib export, feature-bin writing, file
  inventory/checksums, review binding, prepublish readback and durable
  publication. The export adapter separately measures owning readback, cache
  boundary plus receipt binding, and stage-state publication; an immutable
  export recovery gets its own retry readback measurement. These attempt-only
  measurements leave manifest and result identities unchanged. Model training
  also records file verification, Qlib initialization, static-frame conversion
  when selected, train-window loading,
  train-split preparation, model fitting and artifact serialization as
  `model_training/*` substages. Direct API callers can pass `RunTelemetry`
  explicitly. Qlib-enabled
  regression tests in `tests/test_research_chain_phase5.py` compare timed and
  untimed result manifests and exercise a failed export.
  Telemetry publication is on the successful run's critical path: a telemetry
  write failure makes an otherwise successful invocation raise. If the research
  run already failed, telemetry failure is attached as an exception note and
  the original run failure remains primary.
- **Static reviewer documents.** With no command provider, `quality_decisions`
  contains stage decisions, while optional `request_quality_decisions` contains
  resolver envelopes (defaults to the same mapping for legacy documents). This
  removes an uninitialized-variable failure in the static execution path;
  signature/subject validation remains with the owning resolver and stages.

- Failure reasons are a closed set (`src/uq/research_chain/resolver.py:43`): `request_invalid`, `input_unresolved`, `input_tampered`, `lineage_mismatch`, `quality_decision_missing`, `quality_decision_rejected`, `stage_failed`, `store_read_failed`, `overwrite_conflict`, `reproducibility_failed`, `result_reconciliation_failed`. Each maps to a CLI exit code.
- Execute is deliberately not zero-input: it requires already-published governed upstream artifacts, an externally signed stage-plan review, external quality decisions and external scores. This is a design choice to stop unreviewed models or ungoverned data entering results (`docs/layer-architecture.md` §3).
- The v1 dry-run CLI path uses the v1 example request; copying a later-version fixture into it will not be routed as that version.
- Trust material: `require_production_review_key` refuses repository test-mode Ed25519 anchors when `UQ_RUNTIME_MODE=production` (`src/uq/runtime.py:34`), so a test-signed review cannot authorize a production run.

## Verification Evidence

- The shared-kernel request-v12 worktree based on HEAD `604f8e8e4aa3a7c3ef2dbf92a9efd976e828139a` passed targeted schema, walk-forward preflight, v4 owning-store and reconciliation tests. Full local suites passed `2135 passed, 44 skipped, 389 warnings` and `2178 passed, 1 skipped, 454 warnings`; commit `a70f3bf…` passed exact-SHA CI `46277651739` with all 10 dev+real cells, four Qlib cells and F4 green. The real 244-decision paper v4 run was invoked through the stage adapter, not a v12 batch CLI execute; it remains test-key diagnostic evidence.
- `.venv/bin/python -m pytest` → `1265 passed, 28 skipped`; `.venv-qlib/bin/python -m pytest` → `1293 passed, 0 skipped` (the 28 `.venv` skips are Qlib-gated tests). Counts updated by the v6 sample-construction change.
- Current reviewed worktree based on HEAD `22d2121c2eeab5c6b4b792dcfce7dc388b50b56b`: `.venv/bin/python -m pytest` → `1651 passed, 34 skipped`; `.venv-qlib/bin/python -m pytest` → `1684 passed, 1 skipped`. These are local full-suite results, not release-matrix certification.
- Research-chain suites: `tests/test_research_chain_phase0.py`–`phase5.py`, `tests/test_research_chain_release_evidence.py`, `tests/test_research_v4_contract.py`, `tests/test_research_membership_input.py`.
- 2026-11-13 uncommitted v10 binding based on HEAD `9f6397a74005965726b7d9b88d085f1efaeae21f`: `.venv/bin/python -m pytest` → 1,815 passed, 42 skipped; `.venv-qlib/bin/python -m pytest` → 1,856 passed, 1 skipped. These runs preceded the final documentation-only source re-pin. The release gate and real historical v10 run were not executed.
- V11 synthetic request/dry-run, reviewed market and tax preflight, required CLI inputs and v5 backtest input reads: `tests/test_research_v11_tax_paper.py`. That suite also rejects a missing later-fold tax review before the first fold executes. `tests/test_research_v11_full_execute.py` covers the full synthetic CLI execute and result read-back. The direct continuous paper publisher remains covered by `tests/test_paper_v5_stage_adapter.py`.
- The v11 worktree based on `43149dc8db520c8266be78c79f49307a2e6a7c9b` passed `.venv/bin/python -m pytest`: 1,992 passed, 43 skipped, 389 warnings (321.74 seconds). The first full run found two stale test expectations and failed with 2 failed, 1,989 passed and 43 skipped; the source-text assertion became a behavior check, and the unknown-version boundary moved to v12 before the passing rerun. The Qlib full suite first failed four tests because `_build_runner` forwarded the new inputs to the wrong constructor; after moving them to the backtest adapter, `.venv-qlib/bin/python -m pytest` passed with 2,034 passed, 1 skipped and 454 warnings (461.41 seconds). On the final code shape, `.venv/bin/python -m pytest` passed again with 1,992 passed, 43 skipped and 389 warnings (302.85 seconds).
- The subsequent synthetic full-CLI and later-fold preflight worktree based on `9b7b7d910628e95617a7d18f88ed731cf0c62773` passed `.venv/bin/python -m pytest --tb=short -q` (exit 0) and `.venv-qlib/bin/python -m pytest --tb=short` (2,036 passed, 1 skipped, 454 warnings in 532.06 seconds). These runs precede the documentation-only test-count update and source re-pin.
- Paper-stage integration: `tests/test_paper_execution_research_stage_runner.py` and `tests/test_paper_execution_research_integration_phase*.py`.
- CLI dry-run smoke with the shipped fixture: `evidence/research-chain/phase-0/fixtures/research_run_request-valid.json` (documented in `docs/user-guide.md` §6).
- Release record: `evidence/research-chain/release/release-record.json` (v0.8, `release_head` `9f208267e585b0f95a219af2dd3f9367a5fb4d3e`, CI run `34004669663`, 10 covered cells) is verified mechanically by `tests/test_research_chain_release_evidence.py` and `scripts/verify_research_evidence.py`.

## Unknowns and Pending Confirmation

- A complete v9 `execute` from an isolated, freshly populated synthetic data root has passed through the CLI with an external test-key review provider. It proves the code path and owning-store handoffs, not historical coverage, PIT quality, or production authorization. Upstream governed artifacts must still be prepared before execute; see `docs/user-guide.md` §7.
- A synthetic v10 runner execute has read a previously published dataset, verified a test-key signed LightGBM selection credential, trained the selected model and reconciled its model-run/artifact lineage. Credential, parameter and split mismatches fail during request preflight. A later-fold credential failure stops batch preflight before the first fold publishes (`tests/test_research_v10_selection.py`, `tests/test_walk_forward_runner.py`). A full v10 CLI execute with real historical inputs has not been verified.
- V11 synthetic CLI execute and v12 shared-kernel stage/reconciliation are verified. A v12 full batch execute and real historical CLI OOS comparison remain unverified; the directly invoked 244-decision v4 run is recorded separately as diagnostic evidence.
- `UNKNOWN`: a full v7 execute on an owner-provided data root. The v7 schema, signed v6 stage-plan reuse, LightGBM model-definition routing and model-level Qlib training/inference are regression-tested; a full request with real published inputs and one-year OOS evidence is not available in this worktree.

## `adjusted_price_binding`: one partition per session, not a window artifact

`adjusted_price_binding` (schema `config/schemas/contracts/research_run_request_v5.json`) is
`{generation_id, data_checksum_sha256}` with no window field, and
`scripts/publish_adjusted_window.py` publishes **one `canonical/bars_adjusted/adjusted-v2`
partition per session**, each with its own generation id. So a request binds one
session's partition — the schema has never expressed a window-level price artifact, and
no publisher creates one.

This is a real binding constraint, not an oversight to paper over: the **backtest stage**
needs a frame covering every date it trades, because it derives the governed calendar from
the price panel and asserts `set(price_dates) == set(calendar_dates)` plus
`set(decision_dates) ⊆ set(calendar_dates)`
(`src/uq/research_chain/adapters.py:1128-1134`). A request that binds a single-session
partition while its window spans many sessions therefore fails at the backtest stage,
which is exactly what stopped the first full-A v5 execute (cr.md §8.62 续三).

Two consequences, locked rather than assumed:

- **The failure belongs at the backtest stage.** Adding a window-coverage check at the
  dataset stage would turn "the window-level publisher is missing" into "the data is
  wrong", so the coverage invariant stays where it already is and is now tested
  behaviourally (`test_the_backtest_stage_refuses_a_calendar_that_does_not_cover_the_decision_dates`
  plus its positive control).
- **The price frame's own session key is used.** `bars_daily/v2` renames `datetime` to
  `session_date` (`config/schemas/bars_daily.v2.yaml` migration), and the published
  partitions key on whichever the source schema declares, so the backtest reads the
  column the frame carries instead of hardcoding `datetime`.

## Two market-data stores, two layouts, not one

`BacktestMarketDatasetStore` and `MarketDatasetPublisher` are **not** interchangeable:

| | layout | calendar column | consumer |
|---|---|---|---|
| `BacktestMarketDatasetStore` (`src/uq/research_chain/owning_contracts.py`) | `backtest_market_data/dataset=<generation>` | `date` | the backtest stage's calendar/suspension/corporate inputs |
| `MarketDatasetPublisher` (`src/uq/execution/market_dataset_publisher.py:29`) | `<family>/<partition_date>` under `market-datasets/` | `session_date` | paper-execution bindings and the governed-calendar path |

`scripts/publish_market_datasets.py` produces the second. The first is produced by
`scripts/publish_backtest_market_data.py`; the store API also supports isolated
publication by tests and other owning-layer callers.

These are two contracts' entry points, not two copies of the same data, so they must not
be merged by "pointing the backtest at `market-datasets/`". The reason is the binding
schema, not the layout: `backtest_config.v1` pins `calendar_binding`,
`suspension_binding` and `corporate_action_binding` to a **single generation id and a
single checksum** (`config/schemas/contracts/backtest_config.v1.json`), with no window
field and no partition set. A research-chain backtest consumes one whole-window artifact
per family, which is what makes the run reproducible — a fact `partition_set` bindings
(the paper path) do not provide. Changing the backtest to read `market-datasets/` would
therefore change the published contract (`backtest_config.v1`), not just a path, and
belongs to its own round with a maintainer decision.

The window-level publisher for the backtest families is
`scripts/publish_backtest_market_data.py` (store: `BacktestMarketDatasetStore.publish`,
contracts: `config/schemas/contracts/backtest_market_dataset.v1.json` for legacy reads and
`backtest_market_dataset.v2.json` for ordinary current publications, and
`backtest_market_dataset.v3.json` for reviewed special-action event panels, and
`backtest_market_dataset.v4.json` for reviewed same-day dividend resolutions).
v2/v3/v4 generations bind the dataset version, normalized nulls, column dtypes,
window and identity profile; v1 remains
readable with its original identity. Its input sources
are fixed by `specs/layers/paper-execution-research-integration-plan.md` phase 0.5, not
chosen ad hoc:

- **calendar** — the canonical `bars_daily/v2` session directories themselves, so the
  backtest's `set(price_dates) == set(calendar_dates)` invariant holds by construction
  rather than by reconciliation against a second vendor calendar.
- **suspension** — primary source is the bars `status` column; Tushare `suspend_d` is
  recorded as *reconciliation provenance only*, never a second truth. Anything that is
  not `trading` (`suspended`, `delisted`, `unknown`) is recorded as suspended, which is
  the conservative direction.
- **corporate_action** — the same `DividendEventStore` the adjustment chain derives
  factors from, taking only `div_proc=实施` records whose **`ex_date`** falls in the
  window. The announcement date is *not* the membership test: the disclosure store is
  announcement-anchored, so a partition dated before the window is ordinary, and an
  announcement inside the window whose ex-date lands later is not this window's event.
- **corporate_action_events** — the v4 whole-window panel binds ordinary dividend
  entitlements and reviewed exclusions. Its v3 dataset version adds special-action
  coverage and source-document hashes; dataset v4 additionally binds the exact
  review-v3 bytes and one approved settlement event for each resolved same-day
  source group. `BacktestConfigStore` still binds the
  immutable panel generation and checksum through its v4 schema. Strategy,
  benchmark and paper adapters apply the same full-window exclusion union.

A window with no suspensions or no implemented corporate action is a state, not a
missing input, so the publisher emits an explicit negative row rather than an empty
frame (the store refuses an empty frame). Republishing the same window is a skip, not a
refusal — every writer here is immutable, and an interrupted run must resume.

`backtest_config` itself is assembled by `scripts/publish_backtest_config.py`, which
resolves the four bindings from named, already-published artifacts (never inferred from
the filesystem) and re-reads every market binding through its store before publishing,
so a report that disagrees with the store is refused rather than baked into a
content-addressed, immutable config. Its review arrives as
`{"provider_command": [...]}` — the same external-reviewer protocol
`--decision-provider-json` gives the research CLI — because this family's identity is
only determined after the review is bound (cr.md U9). `run_id` and `created_at` are the
fixed zero/epoch values: neither participates in the identity, so a per-run value would
mint a second generation for one dataset and break "this config belongs to this request".
