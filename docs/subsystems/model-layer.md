# Model Layer (Labels, Features, Dataset, Qlib, Training, Prediction)

> Current behavior reference. Last checked: `2026-11-30` for the 1,803,947-row full Qlib export, strict owner readback, repeated reuse lookup and the v3 exposure/model chain against implementation commit `0e8f625`. Its exact-SHA CI/F4 run `46320689889` passed all 11 jobs and all 10 downloaded artifacts matched the commit, result and expected lockfile. Earlier model paths retain their recorded verification; production data quality and independent approval remain separate.

## Responsibilities and Boundaries

This subsystem turns governed factor partitions into published labels, feature schemas, stateless preprocessing, model datasets, Qlib exports and receipts, trained model runs/artifacts, and prediction sets. It owns the *governance* of every one of those families: identity, external quality-decision binding, immutability, and read-back reconciliation.

It does **not** compute factors (`docs/subsystems/factor-layer-and-qlib-adapter.md`) and does not orchestrate (`docs/subsystems/research-chain.md`). Every published family requires an externally signed, reviewed quality decision; a publisher may never self-approve (`evidence/research-chain/release/release-record.json` `external_quality_reviews.publisher_self_approval_forbidden`).

Post-training diagnostic reports have a separate, non-authorizing contract under
[`training-evaluation.md`](training-evaluation.md). Their read path checks a
prediction's declared dataset/label/test-split binding; they are not a new
accepted-model family and cannot replace the quality decisions above.

## Authoritative Sources

| Fact | Authoritative path |
| --- | --- |
| Contract registry, identity rules, quality-decision binding | `src/uq/contracts/model_layer.py:135` `model_manifest_identities`, `:975` `bind_reviewed_quality_decision`, `:1043` `resolve_subject_quality_decision`, `:802` `ModelQualityReviewRegistry` |
| Label construction and horizon semantics | `src/uq/models/labels.py:66` `LabelBuilder`, `:53` `_formula_sha256` |
| Label publication | `src/uq/models/label_store_writer.py:47` `LabelSetWriter` |
| Feature schema | `src/uq/models/features.py:61` `FeatureSchemaValidator` |
| Stateless cross-sectional preprocessing and the row-drop rule | `src/uq/models/feature_preprocessing.py:22` `FeaturePreprocessorBuilder`, `:223` `complete_rows` |
| PIT exposure schema/store and availability validation | `config/schemas/contracts/factor_exposure_panel.v1.json`, `src/uq/models/factor_exposures.py`, `src/uq/research_chain/owning_contracts.py` `FactorExposureStore` |
| Factor neutralization and preprocessing v2 | `src/uq/models/factor_neutralization.py` `neutralize_factor_panel`, `FactorNeutralizationPreprocessorBuilder`; `config/schemas/contracts/feature_preprocessing.v2.json` |
| Dataset split validation (purge/embargo) | `src/uq/models/dataset.py:14` `SplitValidator` |
| Dataset publication | `src/uq/models/dataset_writer.py:28` `DatasetWriter` |
| Qlib export and init receipt | `src/uq/models/qlib_export.py:25` `QlibDatasetExporter`, `:264` `QlibInitReceiptBuilder` |
| Deterministic trainer and artifact store | `src/uq/models/trainer.py:20` `ModelTrainer`, `:102` `ArtifactStore` |
| Qlib runtime trainer | `src/uq/models/qlib_runtime.py:30` `QlibRuntimeTrainer`, supporting `qlib_linear` v1 and `qlib_lightgbm` v2 definitions |
| Diagnostic LightGBM selection budget and external credential | `src/uq/models/lightgbm_selection.py`, `src/uq/models/lightgbm_selection_store.py`, `scripts/run_lightgbm_selection_budget.py`, `scripts/publish_lightgbm_selection_credential.py`, `config/schemas/contracts/lightgbm_selection_*.v1.json` |
| Accepted-factor index (read side) | `src/uq/models/accepted_store.py:14` `AcceptedFactorIndexRuntime` |

Contract schemas live in `config/schemas/contracts/*.json`; manifests for canonical-v2 and factor manifest v1/v2 live in `config/schemas/manifests/`.

Paper manifest dispatch in `contracts/model_layer.py` now accepts v3 config,
plan, result and state schemas alongside v1/v2. The v3 state contract checks
issuer-review lineage, dividend-tax snapshot structure/checksum, payable,
spendable cash and tax-adjusted NAV; the v4 paper template requires empty
initial holdings because no reviewed acquisition-lot import exists. This is
the contract layer consumed by separate v3 owning stores. Research routing is pending.

## Primary Runtime Paths

Producers exist in two forms: owning-layer APIs usable directly, and scripts for the families the research chain binds.

1. **Labels.** `LabelBuilder` computes a 5-trading-day adjusted-close label over the *unfiltered* per-instrument series; eligibility (suspension, limit, listing age, delisting) is applied afterwards, so the horizon counts trading rows, not surviving rows. That ordering is pinned into the manifest by `_formula_sha256`, which includes the row basis in the formula identity. `LabelSetWriter` is the production publisher (`scripts/build_label_sets.py`), defaulting to per-instrument sets and supporting `--combined` for the single set the research chain binds. The publisher reads v1/v2 canonical partitions through `read_canonical_partition`, which verifies the v2 quality report. An optional audited membership selection requires `--membership-root`, `--universe-id` and one `--membership-audit-report` per window year together; it owning-reads the audit-bound monthly snapshots, selects their union and records that provenance in the label manifest. This bounds retrospective diagnostic labels to the audited universe; monthly membership precision and historical PIT quality remain unverified.
2. **Feature schema and preprocessing.** `FeaturePreprocessorBuilder` v1 retains `standardize_cross_section` and `rank_cross_section`. Rank transforms process one feature at a time; the full ordered-feature path writes normalized ranks into one contiguous float64 output matrix, then joins it to copied key columns once. This avoids a full input-panel copy, simultaneous full-panel count/rank temporaries, and one-block-per-feature output fragmentation. `build()` validates the output without first making a redundant copy of its input. Frame fingerprints keep the same stable `instrument, datetime` order and canonical v3 bytes; already sorted keys avoid sorting/copying all feature columns, and normalized timestamps use vectorized NumPy formatting. `FactorExposureStore` v1 publishes immutable Parquet panels with a source approval reference and an external quality decision; `available_at` must be timezone-aware and no later than 15:00 Asia/Shanghai on that row's session. `FactorNeutralizationPreprocessorBuilder` emits `feature_preprocessing.v2`, binds the exposure generation, manifest digest and data checksum, and produces `feature_schema.v2` with `transform_status=neutralized`. Research Chain keeps the existing `feature_preprocessing_binding` field and selects the validator/reviewer family from the bound manifest version; the dataset stage reads the exposure panel again and recomputes OLS before publication. The passed-only policies for `factor_exposure_panel_v1` and `feature_preprocessing_v2` are active in the review registry and pinned by the current trust-anchor digest. The raw Tushare pipeline now emits diagnostic-only market-cap/liquidity exposures, but its source snapshots have no historical provider vintages and the bundle is explicitly ineligible for strict PIT or owning-store promotion until source review. No approved real PIT exposure panel is available. The repository trust anchor uses a test-mode key, which `UQ_RUNTIME_MODE=production` rejects; production review still requires provisioned production trust material. `complete_rows` remains the shared row-drop rule; sample construction still happens before preprocessing and preprocessing never reads labels.

   `scripts/publish_feature_preprocessing.py` reads all sample-bound factor manifests through one verified store traversal. Its `--candidate-frame-out` mode writes the transformed frame, its checksum, manifest and both feature schemas as unsigned review material; it does not publish them. Normal publication still requires a separately signed decision. For neutralization, an exact instrument/session miss fails closed by default. `--drop-missing-exposure-rows` explicitly permits removing those rows; candidate and publication reports then record the source and matched row/instrument counts, missing rows and instruments, fully dropped instruments and `source_coverage_complete=false` instead of presenting the narrower frame as complete source coverage. With a sample-construction input, the feature projection uses a shallow copy because preprocessing does not mutate the source columns.

   A 2022-12-22 diagnostic candidate used all 157 Alpha158 features, the reviewed test-key full-market panel generation `38b451cbc20a713699224cee0203b21dc624f0d917244db446173abb1b1fbb4a`, and industry, market-cap and liquidity controls. The source had 4,901 rows/instruments; 28 rows lacked an exact same-session exposure and were dropped, leaving generation `bba2bffc3a5039998a14e3a418e51a70ffc55c52ca9cd2348b8e61b9721d3434` with 4,873 rows/instruments, no null cells and no duplicate keys. The candidate report SHA-256 is `1fe8e98faf6ced4dc7b9360ea9ef64a2554a2cc8cf2449c6e88d2adc24f07821`; the Parquet byte checksum is `9604df885ce191bdacb51b65d396af6009d23a73eb59d0fbbfa356fede216fff`. It is one observed diagnostic session under a test key, not a published preprocessing artifact or evidence of historical vendor vintage/strict PIT.
3. **Sample construction and dataset.** `scripts/publish_sample_construction.py` joins the ordered factor panel to one label set, applies the declared row policy, and writes a `sample_construction_review_candidate` report plus deterministic Parquet with `--candidate-frame-out`. Candidate mode is review material only; it does not publish or sign. The normal publication path still requires the externally signed `sample_construction_v1` decision. Research Chain v6–v8 validates the sample's factor generations/partition-set, label, universe snapshot and membership-set bindings, then consumes that owner-verified sample frame directly; it does not reload the full factor panel or materialize the universe members again. Preprocessing output receives its label through a shallow frame copy that shares the feature/key blocks and allocates only the new label column. `DatasetWriter` then requires its own externally reviewed quality report, validates the feature schema and unique `(instrument, datetime)` keys for both preprocessing versions, validates splits, serializes, re-reads and reconciles. `SplitValidator` evaluates purge/embargo in **time order**, so a `[validation, train]` declaration is not mistaken for a leak.

   The local 2022–2023 test-key diagnostic uses 1,812,339 owner-read sample rows and a separately audited 157-feature rank frame. Its 122/39/244-session train/validation/test split was frozen before model outcomes, with five-session purge and two-session embargo. `DatasetWriter` published and read back generation `f66fff65322140af9c965725f4408b30b65ce2e70d6a0fff9fa67e8a5f16db7f`; the candidate preview and publication reports are under gitignored `data/trading-grade-history/reports/`. This is a test-key diagnostic and does not establish historical PIT or production quality.
4. **Qlib export/receipt.** `QlibDatasetExporter` produces a Qlib-initializable layout and an init receipt; it does not import or install Qlib. Identity fields (`generation_id`, `manifest_digest_sha256`) are finalized **before** the receipt is written to disk, because only a resume path reads the persisted receipt — which is exactly how an earlier defect stayed invisible.
5. **Training.** `ModelTrainer` requires a reviewed definition, an explicitly declared `train_period` (fitting on the full frame would leak validation/test labels), and rejects non-finite features or labels before solving, so a NaN model can never be published with a legitimate checksum. `QlibRuntimeTrainer` verifies every governed export file and fits only the declared train interval. Research Chain passes the frame returned by `DatasetWriter.read` through Qlib `StaticDataLoader`; callers without that owner-verified frame retain the `.bin` `QlibDataLoader` path. Full-window parity against Qlib 0.9.7 produced identical train keys, ordered columns, dtypes and values for 1,196,803 rows × 158 columns. Static loading avoids opening hundreds of thousands of provider files for the training frame while preserving the export integrity check. `uq-research-run --qlib-kernels N` controls the legacy per-instrument reader count (default 4; must be positive); the static path does not use those workers. The artifact's `runtime_version` binds the Qlib runtime; the research chain passes it to the runtime guard so a model trained under one Qlib version is never scored under another.
6. **Prediction.** `PredictionBuilder` publishes prediction sets. `score_decision_dates` loads and scores reviewed `qlib_linear` and `qlib_lightgbm` artifacts. On a fresh Research Chain run it receives the owner-verified dataset frame and uses Qlib `StaticDataLoader` only for the requested dates; it reuses the training stage's full export-content verification because scoring does not read the `.bin` files. A resumed run or standalone call without that same-run verification hashes the export before scoring and retains the `.bin` `QlibDataLoader` path. The static path computes the same `unscorable_rows` count from the export instrument/date inventory without allocating a dense instrument-by-date frame. The Research Chain runner's artifact routing boundary is described in `docs/layer-architecture.md` §2.

### LightGBM model and candidate paths

`ModelDefinitionBuilder` keeps v1 definitions for `regularized_linear` and
`qlib_linear`; v2 defines `qlib_lightgbm` with `joblib-v1` serialization. The
Qlib trainer fits the declared training split, binds both Qlib and LightGBM
runtime versions in the artifact manifest, and `score_decision_dates` refuses a
LightGBM runtime version mismatch before scoring. A regression integration
trains the v2 definition, publishes the artifact through `ArtifactStore`, then
scores a requested date from the verified Qlib export.

Research Chain request templates v1–v6 retain model-definition template v1;
request v7 selects a reviewed model-definition template v2 for
`qlib_lightgbm`. Request v8 keeps that model route and adds the independently
versioned portfolio-definition template v3. Its risk-return binding is part of
the reviewed request, while return publication and covariance checks are owned
by the portfolio subsystem. The request schema, model-stage builder and route
are covered by regressions. A same-cost, same-portfolio comparison against
`qlib_linear`, one-year OOS performance and contribution concentration remain
empirical acceptance work.

The bounded candidate research path:

`scripts/select_lightgbm_candidate.py` reads a dataset through `DatasetWriter.read`,
so manifest identity, checksums, feature schema and declared split coverage are
checked before model fitting. `select_lightgbm_candidate` in
`src/uq/models/lightgbm_selection.py` requires the declared train, validation and
test splits, rechecks purge/embargo separation, and caps one invocation at three
distinct candidate parameter sets. The v2 diagnostic protocol accepts exactly
four bounded LightGBM parameters per candidate; it does not let candidates
override the fixed seed, thread count or objective. Each launched trial records
its parameters and passed/failed status. A failed trial records the exception
type and bounded reason; selection proceeds among successful trials. If every
trial fails, the exception carries a failed receipt and the CLI writes that
receipt without publishing a model or predictions. The CLI rejects an existing
output directory so a failed run cannot leave a stale model alongside its
receipt. On success it writes the model and prediction Parquet, reads both back
against the receipt checksums, then writes the passed receipt last. It selects only by mean daily cross-sectional RankIC
on validation, then refits the selected parameters on the train split, matching
the baseline fit window, and
emits test predictions. Test labels are not read for fitting, selection, or the
receipt. The receipt binds dataset generation/digests, feature order, split
windows, all launched candidates and failures, and successful model/prediction
checksums.

The selector checks infinities one feature at a time and adds its date helper to a shallow frame copy. Its train, validation and test slices still allocate their own data, but the check no longer holds a second full float64 panel and the date helper does not copy the verified full dataset. A regression confirms the input frame is unchanged.

On the local 2022–2023 test-key diagnostic dataset, the frozen three-candidate selector chose 120 trees, 31 leaves, learning rate 0.03 and minimum leaf size 60 by 39 validation sessions. Its 1,094,263 test scores were compared with an actual Qlib `LinearModel` fitted through `StaticDataLoader` on the same 495,859 training rows. The Qlib diagnostic deliberately supplied no validation or test labels to the handler; it did not create a governed Qlib export or model artifact. Across 244 test sessions, mean daily RankIC was 0.04329 for Qlib linear and 0.02205 for LightGBM, with a paired HAC lag-4 mean difference of -0.02124 (t=-2.10). The v2 report under gitignored `data/trading-grade-history/reports/history-annual-predictive-pair-v2-20261122.json` binds both prediction checksums and a separate 244-row daily IC artifact; its readback recalculates the HAC values. No costed execution or independent production review follows from this predictive result.

The follow-up v3 neutralized diagnostic used the 424-session SW2021/market-cap/liquidity exposure generation `0188e5113686044fbd3c2541721987c4be7a8b9d3c50494f1d172c295986da30` and published feature preprocessing `d3b41eebdfc8f80ca44d0a016bd831a702660b7fc3d4a9e5b427ad71cb2dba4a`. The 2,136,794-row full-market panel derives ten null `turnover_rate_f` values from `turnover_rate * float_share / free_share` only when every input is finite and nonnegative and `0 < free_share <= float_share <= total_share`; each source key and the formula are recorded in the manifest. Seven derived rows enter the 1,812,339-row sample. The remaining 8,392 rows lacking an exact three-control exposure are disclosed as 8,320 missing effective SW2021 intervals and 72 explicit prior-session `suspend_d(S)` cases with no `daily_basic` row. The main path applies listwise exclusion and does not fill zero or invent `UNKNOWN`; a separately labelled sensitivity group would require its own review. The model dataset contains 1,803,947 rows across 4,732 instruments and 419 sessions and generation `c87dc935ba8e777eeb09e0b7a33d666adc1a9a2b6fbd9170c62d929acedeb01e` passed owning-store readback. Train/validation/test contain 492,918 / 162,794 / 1,089,775 rows. The governed three-candidate LightGBM budget selected 60 trees, 7 leaves, learning rate 0.08 and minimum leaf size 30; its reservation, result and test-key credential are separately read back. On the same 244 test sessions and 1,089,775 key pairs, Qlib linear mean daily RankIC was 0.026756 (HAC lag-4 t=5.861), LightGBM was 0.021018 (t=2.385), and the paired LightGBM-minus-linear difference was -0.005738 (t=-0.565). The candidate dataset is therefore not evidence for replacing the linear baseline, and historical vendor vintage/strict PIT remain unverified.

The costed replay preserved that verdict: LightGBM lost 4.8879% while linear lost
8.0464%, so the candidate's annualized excess was 3.1940% (IR 0.1718), but the
same-cost equal-weight benchmark lost only 0.5069%. LightGBM therefore trailed
the benchmark by 4.4323% annualized (IR -0.1689), and its 2023-only excess versus
linear was -2.8089% (IR -0.2353). The costed result is diagnostic evidence
against model replacement, not a formal quality conclusion.

The corresponding NAV attribution reports reconcile each account to its final
NAV across 249 sessions. Linear attribution `77eb39dd324d2234494dff9d600bcf377ec87dae7e834d4ad93dddc91aa82b18`
used 232 industries with no unclassified PnL; LightGBM
`a297f16d77a80692d092baa2a80fe650d39d7f9c4cf45bf8feff0d9ea172c520`
used 313 industries with CNY -293.21 unclassified. Both bind the reviewed
industry-only exposure panel `2053a1d8314d9651a2e89b570c794a6c2645a8350676151368663740b5269e66`
and retain the non-PIT diagnostic status.

`scripts/run_lightgbm_selection_budget.py` is the governed diagnostic entry
point. It reads the dataset through `DatasetWriter.read`, reserves one ordered
set of one to three candidates per dataset generation **before fitting**, then
publishes a passed or failed result. The reservation freezes the dataset
generation/digests, feature order, three split windows, candidates, seed,
thread count and budget. A later process cannot reserve the same dataset again,
even if the earlier process stopped before publishing a result; an incomplete
reservation is reported as incomplete rather than silently retried. Results
bind the reservation and checksum the receipt and optional model/prediction
files; the store verifies those files before atomic publication and on read.
The store accepts a symlink-spelled root but rejects links within it. This is
a **cross-run diagnostic budget**, scoped to one dataset generation. The older
`select_lightgbm_candidate.py` remains a standalone per-invocation diagnostic
path without that budget.

An external reviewer may issue a signed `lightgbm_selection_v1` quality
decision for a **passed** result generation and its manifest content digest.
`scripts/publish_lightgbm_selection_credential.py` reads that decision from a
separate JSON file; it never signs. The store verifies the reviewer's signature,
all four required passed checks, the immutable result and its model/prediction
files, then publishes a content-addressed credential. Credential readback
repeats these checks. A failed selection cannot receive a credential. The
binding is in the model quality registry and its updated trust-anchor digest;
the repository's test key remains rejected in production runtime mode.
`LightGBMSelectionStore.verify_for_training` compares an owning-reader dataset
manifest and validated model definition against that signed result: dataset
generation/digests, feature order, all three split windows, selected
four-parameter set, selection metric, fixed seed and the single-thread runtime
setting must match. It returns credential/result/definition generations and
refuses changed parameters before fitting. Research request v10 calls this
verifier after its dataset stage and checks the resulting model-run and artifact
lineage again before publishing the research result.

Use `--extra gbdt` for runtime installation; `dev` also includes LightGBM so
regression tests exercise the model. No independent real-data credential has
been issued. V10's signed selection and model lineage has passed a synthetic
Qlib end-to-end run with a test key; historical input quality and independent
production review remain open.
The regression in `tests/test_lightgbm_selection.py` changes only test labels and
asserts that model bytes, selected parameters and test scores stay identical.

## Multiple Implementations / Entry Points

- **Two trainers.** `ModelTrainer` (deterministic NumPy ridge, `regularized_linear` only) and `QlibRuntimeTrainer` (real Qlib model API). The Qlib one is exercised where the Qlib extra is installed; Qlib-gated tests skip in an environment without that extra.
- **Two label publication modes** — per-instrument (default) and `--combined` (one set covering all instruments). The research chain binds exactly one set, so an execute run needs `--combined`.
- **Producers vs. read-only families.** For a v5 execute, publishers ship for factors, universe snapshots, label sets and feature preprocessing; `adjusted_price` and `backtest_config` have write-side APIs in `src/uq/research_chain/owning_contracts.py` (`AdjustedPriceDatasetStore` at `:89`, `BacktestConfigStore` at `:358`) but only test helpers call them today (`docs/user-guide.md` §7).
- **Deprecated exporter.** `src/uq/exporters/qlib.py` is outside the accepted path; `src/uq/models/qlib_export.py` is the governed one.

## State and Data Contracts

Each family is content-addressed and immutable: `<family>/generation=<id>/{manifest.json,data.parquet}` or the family-specific layout, with `generation_id` recomputed over the manifest minus itself and a manifest digest bound to the same payload. Publication takes a lock, writes a staging directory, reads the artifact back, and reconciles dtype/column/row/fingerprint against what the manifest declares before atomically renaming. An existing partition raises a conflict rather than being overwritten.

The shared contract loader now dispatches backtest config/result v5 to separate
schemas. The backtest owning stores retain their existing quality-decision
binding families while validating the v5 account and tax-review fields; the
portfolio subsystem owns the v5 tax calculation and result-ledger readback.

Quality decisions are Ed25519-signed and bound to a subject generation; `bind_reviewed_quality_decision` refuses a decision that is not reviewed, not bound to this subject, or signed by a repository test-mode key while `UQ_RUNTIME_MODE=production` (`src/uq/runtime.py:34`).

The model-quality registry includes passed-only review bindings for the four
paper execution v2 families and four separate v3 tax-aware families. The
trust-anchor registry digest commits to these policies while retaining the
existing public test key; no v1 or v2 paper policy changes.
`quality_decision.v1` and `model_quality_report.v2` accept the added v3 binding
names. The v2 and v3 paper stores enforce each exact check-name set and verify
the signed subject on publication and readback. Production mode rejects the
repository test key.

## Qlib export identity and read-time verification

Two facts about `QlibDatasetExporter` that are not visible from a call site:

1. **The identity is content-derived, not passed in.** ``export`` derives
   ``export_generation_id`` by hashing the files it produced (including each file's
   checksum and byte size), so the id cannot be known before the files exist. History:
   the original implementation used the caller-supplied ``generation_id``; the change
   that bound quality reports to the export's real identity moved derivation inside
   the function. The consequence is that a caller holding only the *dataset* generation
   id cannot locate the export — the two ids differ, and one is not derivable from the
   other without staging the same bytes.
2. **``provider_uri_sha256`` and ``export_layout`` sit outside the identity.** A URI
   says where the artifact will be read from, not what it contains, so two runs with
   different URIs produce byte-identical exports with the same id. That is why a
   content comparison cannot detect a cross-URI reuse, and ``read()`` accepts an
   optional ``provider_uri`` and refuses a mismatch. The check is read-time because at
   write time there is no "correct" URI to compare against.

``exporter_fingerprint`` is *inside* the identity, so a mismatch is already refused as
a generation mismatch — do not add a second check for it.

When a runner attempt supplies telemetry, the exporter reports elapsed time for
feature-bin writing, file inventory, export identity and external review
binding, staging readback, and durable publication. The callback records a
failed feature-write or review-binding step before the exception propagates.
These measurements stay in the attempt receipt and do not alter export bytes,
manifest identity or external quality binding.

The writer computes each file checksum from the exact serialized bytes in
memory and registers its path, checksum and size in the pending manifest file
list. When the dataset already has the required export columns in order, the
exporter shares feature blocks with the verified input while normalizing keys
in a separate shallow frame; it does not mutate the input. The inventory step
recursively walks the staging tree in sorted order to
reconcile paths, sizes and zero-byte files against that list without retaining
all discovered `Path` objects; it does not reopen feature bins to hash them.
The manifest's full `files` array still stays in memory because export identity
binds every entry. The prepublish readback hashes every on-disk file before the
atomic publish. `read()` defaults to a strict content-hash check. Its
inventory and file checks walk the directory tree once without materializing
all discovered paths; manifest entries can be in any order. Exact inventory,
sizes and, in strict mode, every checksum remain required. Its
`verify_content=False` mode still verifies the signed quality report, exact
inventory, file existence and byte sizes, but skips file-content hashes; use it
only when `QlibRuntimeTrainer` immediately follows and performs the full hash
before choosing either loader. The Research Chain static path does not open the
`.bin` files for the training frame, but still verifies them before fitting and
binds the export into the model run. A fresh Research Chain passes the
export-stage manifest/snapshot directly to training, avoiding redundant
read-side scans. A resumed model stage does the structural read first and then
the trainer hashes. Final result reconciliation retains a strict read. Direct
exporter callers retain strict verification by default. This removes repeated
adjacent scans without changing the manifest schema, identities or Qlib layout.

When a dataset name already has published exports, the Research Chain first
derives the exact candidate export identity from the current frame and the
bytes that would be written, without creating staging bins. It validates the
current quality decision and strictly reads any matching generation, including
provider URI, inventory and all content hashes. A matching export is reused;
an absent generation follows the ordinary immutable writer. If a dataset name
has unrelated exports, deriving a new generation can therefore do the feature
conversion twice. Direct `export()` retains its immutable overwrite refusal.

When telemetry is supplied, the trainer separately measures full export-file
verification, Qlib initialization, static-frame conversion when selected,
train-window data loading, train split preparation, model fitting and artifact
serialization. These timings remain in
the attempt receipt and do not alter model or result identities. Full-scale
stage durations are recorded in `trading-grade-progress.md` when measured.
The research-chain adapter records its later owning export readback, cache and
receipt binding, and stage-state publication in the same attempt telemetry;
those steps are outside the exporter manifest.

The full-window parity benchmark read 833,611 export files for verification in
374.48 seconds. Qlib `DataHandlerLP` loading from those `.bin` files took
322.02 seconds; `StaticDataLoader` produced the same `1,196,803 × 158` frame
with a matching SHA-256 in 8.07 seconds, including the isolated benchmark's
Parquet frame read. Static handler preparation alone took 1.04 seconds. This is
a data-loading comparison, not a full Research Chain before/after run; complete
export verification still takes about 374 seconds.

The 2026-11-29 current-worktree full export used dataset generation
`c87dc935…` with 1,803,947 rows, 4,732 instruments, 419 sessions and 157
features. Qlib's one-file-per-instrument-per-field layout produced 747,656
`.bin` files and 747,660 files including the manifest/calendar/mapping files,
totalling 1,304,478,033 bytes. The export generation was `5e088e45…`; strict
owner readback and a second identity-only reuse lookup both recovered the exact
manifest. On macOS arm64 with the filesystem near 97% used, peak process RSS was
5,694,685,184 bytes (5.30 GiB) and resource `ru_maxrss` matched the in-process
measurement. The measured stages were 125.92 s feature writing, 28.72 s
inventory, 16.49 s review binding, 268.23 s prepublish hash readback, 234.39 s
durable fsync/publish, 330.00 s independent strict owner readback and 360.68 s
for the repeat-run identity plus strict reuse check. Dataset owning-read was
139.60 s; full export/readback/reuse end to end was 1,507.64 s.

These numbers must not be compared mechanically with the older 833,611-file
benchmark: the dataset, file count and local filesystem pressure differ. They do
identify the current bottleneck precisely. Writing/checksumming the bytes is
not dominant; opening, hashing and fsyncing hundreds of thousands of tiny files
is. The current Qlib layout requires one provider file per instrument/field, so
zero-copy or a single concatenated file would change the Qlib provider contract.
The implemented optimizations therefore remove duplicate hashes and adjacent
rescans, compute digests from write buffers, use the owner-verified in-memory
frame for Qlib static loading, and reuse only after a content-derived identity
and full readback. The remaining options are parallel metadata hashing with a
bounded worker pool, a separately reviewed sharded inventory contract, or a
different Qlib provider implementation; each needs its own performance and
integrity evidence.

**A retry of the same request and run does not republish.** ``ResearchChainRunner``
resumes from the stage ledger (``_resume_from_passed_stages``): a stage recorded as passed is
skipped, so the writer is never reached twice for one run. There is deliberately no
"already exists" recovery at the call site -- the refusal is the correct answer when a
*different* run reaches a writer with content whose identity it has already published,
because the identity is a content hash and does not encode the run.

## Constraints, Failures, and Compatibility

- `scripts/build_label_sets.py` now pins the exact security-master listing-date
  map before publishing labels (`src/uq/models/listing_snapshot.py`). Snapshots
  live under `<label-root>/listing_date_snapshots/generation=<sha256>.json`;
  identities cover source, version and the complete mapping. Publication is
  immutable and idempotent, and reads reject changed bytes, invalid dates,
  invalid instruments and in-store symlinks. A missing listing date fails before
  snapshot or label publication. `--listing-snapshot-generation` reuses a saved
  mapping without calling the vendor; the publication report binds its identity
  and path. The label-v1 formula, eligibility semantics and checksum remain
  unchanged (the existing input checksum already includes listing dates).
  This preserves a reproducibility input; it does **not** certify a historically
  complete PIT universe. Older label sets remain readable but their missing
  original maps cannot be reconstructed by this change. Regression verification:
  `tests/test_listing_snapshot.py`, `tests/test_build_label_sets.py`.

- The v1 five-session formula multiplies raw `bars_daily/v2.close` by the vendor
  `adj_factor` once. `scripts/build_label_sets.py` now rejects an already
  adjusted schema before reading or publishing data; passing
  `bars_adjusted/adjusted-v2` would double the factor. The frozen baseline
  binds raw bars, so this guard prevents future mispublication without rewriting
  historical labels. The [trading-grade label audit](../trading-grade-label-audit.md)
  quantifies the old close decision versus later open execution legs and
  documents unresolved PIT delisting and terminal-price evidence.

- Null handling is policy, not accident: a null label means "insufficient future rows" and is dropped before finiteness checks; a null feature makes a row unusable for learning but is preserved for inference. Folding the two into one policy either hides defects or deletes valid rows.
- Training on a frame that spans all splits is refused; `train_period` is mandatory.
- Qlib runtime processors are disabled unless they consume a governed preprocessing manifest (`specs/architecture.md` §11.4).
- A receipt persisted before its identity is finalized is a permanent on-disk defect; the write order is now identity-first and locked by `tests/test_model_qlib_export.py:173` `test_persisted_receipt_carries_its_final_identity`.
- Semantic or unit changes require a new version (`AGENTS.md`); the adjustment-snapshot history at `src/uq/contracts/adjustment_snapshot.py:25` records why.

## Verification Evidence

- The full-export worktree based on HEAD `604f8e8e4aa3a7c3ef2dbf92a9efd976e828139a` produced 747,660 files/1.304 GB with 5.694 GB peak RSS and recovered the same generation through strict owner and reuse readbacks. Full local suites passed `2135 passed, 44 skipped, 389 warnings` and `2178 passed, 1 skipped, 454 warnings`. The later 2026-11-30 engineering implementation `0e8f625` passed exact-SHA CI/F4 run `46320689889`; all ten downloaded artifacts matched that commit, `test_result=passed` and the expected dev+real or Qlib lockfile, and F4 succeeded. The data still used a test-key quality decision and does not certify production timing or independent approval.
- On 2026-11-22, the retrospective 2022–2023 Alpha158 sample candidate was
  independently recomputed from all 424 owning-read factor partitions, the
  governed daily membership set and the published label set. Of 2,097,277
  factor rows, 1,860,305 belonged to visible members; 23,338 absent label
  keys and 24,628 null labels left 1,812,339 selected rows over 419 sessions.
  Every selected feature and label value matched the candidate. A separate
  test-key diagnostic decision then authorized an isolated
  `SampleConstructionStore` publication; `read_frame` verified the signed
  quality binding, data checksum and logical fingerprint. Its generation is
  `f556e7f6ddc7a57a43294b5200e5b1853c1c84709ecc06cb6702a84173ac8a79`.
  Evidence is under gitignored `data/trading-grade-history/reports/`.
  Historical vendor vintage and strict PIT remain unverified, and this test
  signature is not independent production quality approval. No annual model
  dataset or comparison was published by this step.
- 2026-11-03 worktree based on HEAD `334a12c84bc22698d065e215f846365a1f93c5b4`: Qlib train-only handler bounds, configured worker count, and CLI forwarding/rejection were covered by targeted tests (8 passed); `.venv/bin/python -m pytest` → `1658 passed, 38 skipped, 329 warnings`; `.venv-qlib/bin/python -m pytest` → `1695 passed, 1 skipped, 332 warnings`. A separate Qlib 0.9.7 full-input read benchmark loaded 1,230,325 train rows across 5,276 instruments and 158 columns in 365.766 seconds at 4 workers; this excludes model fitting and export verification, so it is not a full model-stage timing.
- `.venv/bin/python -m pytest` → `1191 passed, 25 skipped`; `.venv-qlib/bin/python -m pytest` → `1216 passed, 0 skipped`. Counts updated by the change that adds the read-time provider-URI verification section above.
- The 2026-10-31 worktree at HEAD `cd1befb4b5fcbe954e16aea148cc2332dbc1dc21` ran `.venv/bin/python -m pytest` → `1537 passed, 33 skipped` and `.venv-qlib/bin/python -m pytest` → `1569 passed, 1 skipped`; `tests/test_factor_neutralization.py` covers the owning exposure/preprocessing v2 dataset replay path as well as residualization. The historical counts above remain tied to the earlier verification.
- After trust-anchor activation and review fixes, sequential worktree suites passed: `.venv/bin/python -m pytest` → `1563 passed, 33 skipped`; `.venv-qlib/bin/python -m pytest` → `1595 passed, 1 skipped`. `tests/test_factor_neutralization.py` also asserts the two policies are active and the default anchor verifies the registry digest.
- Current reviewed worktree based on HEAD `e4b673186929a56bfa6235f809199f2403ed1357`: `.venv/bin/python -m pytest --tb=short` → `2110 passed, 44 skipped, 389 warnings` (364.18 s); `.venv-qlib/bin/python -m pytest --tb=short` → `2153 passed, 1 skipped, 454 warnings` (542.76 s). These are local full-suite results, not release-matrix certification.
- Model-layer suites: `tests/test_model_layer_contracts.py`, `tests/test_model_labels_dataset.py`, `tests/test_model_features_dataset_writer.py`, `tests/test_feature_preprocessing.py`, `tests/test_factor_neutralization.py` (residualization, active review-policy binding and v2 dataset replay), `tests/test_model_trainer.py`, `tests/test_model_qlib_export.py`, `tests/test_model_predictions.py`, `tests/test_model_end_to_end.py` (partly Qlib-gated), `tests/test_build_label_sets.py`, `tests/test_label_set_writer.py`, `tests/test_drop_unlabeled_rows.py`, `tests/test_accepted_store_runtime.py`, `tests/test_model_store_isolation.py`, `tests/test_release_acceptance.py`.
- Acceptance matrix: `evidence/model-layer/acceptance-matrix.json` records 59 requirements, 59 passed, 0 blocked, each citing an exact `test_id`.
- Release binding: `evidence/research-chain/release/release-record.json` binds v0.8 to `release_head` `9f208267e585b0f95a219af2dd3f9367a5fb4d3e`, CI run `34004669663`, 10 covered environment cells, and declares the factor-layer reference-price provenance limitation.
- Quality-decision trust anchors: `config/model-quality-trust-anchor.v1.json`, `config/risk-review-trust-anchor.v1.json`, `config/research-stage-plan-review-anchor.v1.json`, `config/research-stage-plan-review-anchor.v3.json`, `config/research-stage-plan-review-anchor.v4.json`, `config/research-stage-plan-review-anchor.v5.json`.

- 2026-11-13 uncommitted worktree based on HEAD `9f6397a74005965726b7d9b88d085f1efaeae21f`: bounded LightGBM selection v2 candidate/failure and CLI receipt readback regressions, `.venv/bin/python -m pytest tests/test_lightgbm_selection.py tests/test_select_lightgbm_candidate_cli.py -q` → 15 passed; `.venv/bin/python -m pytest` → 1,801 passed, 41 skipped, 329 warnings. The Qlib full suite and release gate were not run for this independent diagnostic selector change.
- 2026-11-13, same HEAD with uncommitted diagnostic budget store: `.venv/bin/python -m pytest tests/test_lightgbm_selection_store.py tests/test_lightgbm_selection.py tests/test_select_lightgbm_candidate_cli.py -q --tb=short` → 22 passed; `.venv/bin/python -m pytest` → 1,808 passed, 41 skipped, 329 warnings. The full run preceded the final documentation-only evidence re-pin; the source-pin test was rerun after that re-pin. Qlib full suite, live data and release gate were not run for this selector/store change.
- 2026-11-13, same HEAD with external selection credential binding: `.venv/bin/python -m pytest tests/test_lightgbm_selection_store.py tests/test_trading_grade_source_pins.py -q --tb=short` completed with exit 0 (the extra `-q` suppressed the summary); `.venv-qlib/bin/python -m pytest tests/test_research_v9_full_execute.py -q --tb=short` completed with exit 0 (summary likewise suppressed); `.venv/bin/python -m pytest` → 1,811 passed, 41 skipped, 329 warnings in 194.26 seconds. The full run preceded the final documentation-only evidence re-pin. Qlib full suite, real independent review, live data and release gate were not run.
- 2026-11-13, same HEAD with the pre-training signed-selection verifier: `.venv/bin/python -m pytest tests/test_lightgbm_selection_store.py --tb=short` → 11 passed; `.venv/bin/python -m pytest` → 1,812 passed, 41 skipped, 329 warnings in 173.60 seconds. The full run preceded the final documentation-only evidence re-pin. No Qlib training behavior or release contract changed in this step; Qlib full suite, live data and release gate were not run.
- 2026-11-13, same HEAD with uncommitted v10 research binding: `.venv/bin/python -m pytest` → 1,815 passed, 42 skipped, 329 warnings; `.venv-qlib/bin/python -m pytest` → 1,856 passed, 1 skipped, 332 warnings. The Qlib suite includes a signed-selection synthetic full runner execute and model-run readback tamper rejection. Both full runs preceded final documentation-only source re-pinning. Live data, independent production review and the release gate were not run.

## Unknowns and Pending Confirmation

- A standalone always-on Signal/Inference service is not provided. Within Research Chain, prediction scores can be supplied through `--scores-json` or inferred from the reviewed artifact trained by that run (`src/uq/research_chain/cli.py`, `src/uq/research_chain/adapters.py`).
- `UNKNOWN`: no approved historical source currently supplies point-in-time industry, market-cap and liquidity exposures. Synthetic test fixtures prove the pipeline contract only; they are not production data.
- `UNKNOWN`: coverage of `QlibRuntimeTrainer` rejection paths (single train split, export calendar not covering the window) in an environment without Qlib — those paths only execute under the Qlib extra, so `.venv` green is not evidence for them.
