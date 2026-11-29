# Training Evaluation Diagnostics

> Current behavior reference. Last checked: `2026-11-30` for the repaired 252-session continuous accounts, tradeability-aware benchmark v3, governed market-state maps and the shared-kernel paper v4/v5 reconciliation against the worktree based on HEAD `40dac73`. The benchmark-v3 implementation commit `e3932c4` passed exact-SHA CI run `46293724726`; the final docs/evidence commit passed run `46296013680`. Live-source and independent approval remain separate.

This subsystem adds recomputable research diagnostics and a fixed walk-forward
protocol for the trading-grade training plan. Its metric readers consume
published backtest results, predictions, labels and dataset manifests. The
walk-forward adapter delegates fitting to the existing research runner; it never
implements a second estimator or signs quality decisions. Its
`research_evaluation.v1` report is accepted by no model-publication, promotion or
order gate. This is additional evidence, not a production approval.

## Entry Points and Contracts

- `scripts/evaluate_training.py`: CLI over the owning read-side stores.
- `scripts/publish_backtest_calendar.py`: publish the whole-window session
  calendar only after exact agreement between Tushare `trade_cal` and the
  independent Sina index calendar.
- `scripts/build_label_sets.py`: publish one or per-instrument label sets from
  canonical bars, a pinned delisting snapshot, and an owning-store calendar.
- `scripts/publish_qlib_factor_partitions.py`: compute reviewed Alpha158 on the
  sparse observed bar panel without choosing stocks by full-window survival;
  incomplete factor vectors are excluded and reported per session.
- `src/uq/evaluation/report.py`: `paired_backtest_inputs`,
  `published_ic_inputs`, `EvaluationReportStore`.
- `scripts/compare_training_models.py`, `evaluation/model_comparison.py`:
  compare one passed `qlib_linear` run with one passed `qlib_lightgbm` run only
  after verifying the same owning dataset bytes, features, labels, split,
  portfolio template, test window and reviewed v3 backtest economics.
- `scripts/build_market_regime_map.py`,
  `evaluation/market_regime.py`, `market_regime_map.v1.json`:
  publish an immutable `up`/`down`/`sideways` map from the governed calendar and
  raw-price store bound to one equal-weight benchmark result. Classification
  uses the cross-sectional median
  `(close * adj_factor)[t] / (close * adj_factor)[t-1] - 1`, excludes
  non-trading, missing, non-finite and non-positive price/factor rows, and
  records the fixed sideways threshold and minimum paired-instrument count.
- `src/uq/evaluation/metrics.py`: pure return and cross-sectional IC calculations.
- `src/uq/evaluation/benchmark.py`: point-in-time equal-weight,
  market-cap-weighted, and industry-neutral benchmark target weights;
  `BenchmarkWeightStore` publishes immutable panels bound to PIT membership,
  exposure, config and strategy rebalance-schedule inputs. v1 keeps the original
  complete-member requirement; v2 explicitly records listwise exclusions,
  available-member counts and a research-diagnostic scope; v3 adds
  tradeability-aware exclusions and byte bindings for execution facts and
  suspension panels.
- `scripts/run_benchmark_backtest.py`, `evaluation/benchmark_backtest.py`:
  publish a benchmark backtest on a reviewed strategy result's v3/v4/v5 config and
  rebalance dates (including a continuous walk-forward result), re-reading raw
  prices, calendar, execution facts and market guards through their owning stores.
  For v3, each decision-date member is checked on the next governed execution
  session: suspension and missing execution facts are explicit exclusions before
  market-cap or industry controls are applied. The panel records both kinds
  together and requires `available + excluded == original membership` every day.
  The v3 exclusion set uses only company-action rows inside the reviewed window;
  the v4/v5 rights/special-exclusion set filters constituents but is carried by the reviewed
  event panel, not passed as a separate v3 exclusion argument to the engine. V5
  also requires the same issuer tax review as the strategy config and verifies
  tax-ledger bytes on an immutable result retry.
- `config/schemas/contracts/research_evaluation.v1.json`: new diagnostic
  contract. Existing backtest, dataset and prediction contracts are unchanged.
- `scripts/run_walk_forward.py`, `walk_forward.py`, `walk_forward_runner.py`:
  session-based rolling/expanding plans and execution of pre-reviewed requests.
- `scripts/run_walk_forward_continuous_backtest.py`,
  `evaluation/walk_forward_continuous.py`: re-read verified OOS targets and replay
  them through one shared-capital v3/v4/v5 backtest with an immutable evidence receipt.
  When the reviewed rebalance interval exceeds one session, the replay derives
  scheduled decision dates separately for each fold, matching each fold's phase;
  the schedule is bound into the target-sequence identity. A benchmark tied to
  that continuous receipt reuses the reviewed strategy's daily schedule.
- `scripts/compare_walk_forward_folds.py`,
  `evaluation/multifold_comparison.py`, and
  `walk_forward_multifold_comparison.v1.json`: publish a separate immutable
  comparison of every independent fold. Publication and readback re-read the
  plan, both passed attempts and every per-fold model-comparison report;
  require exact planned sessions, research-result/dataset/backtest bindings,
  and equal cost, execution, risk and initial-capital settings across folds.
  The report retains every fold's metrics and compounds the archived daily
  returns under an explicit fold-reset/reinvestment assumption. This is a
  diagnostic calculation; it does not account for cross-fold liquidation,
  trades or costs and is never labeled continuous-account PnL. Source report
  archives are checksum checked and their metrics recomputed on each read;
  the multi-fold reader does not re-execute the upstream research runs.
- `scripts/run_backtest_stress.py`, `evaluation/stress.py`: externally reviewed
  v3 cost/capital replays and recomputable `backtest_stress.v1` diagnostics.
- `scripts/reconcile_paper_backtest.py`, `evaluation/paper_reconciliation.py`,
  `evaluation/paper_v4_reconciliation.py`: one-session or complete-window
  paper/v3 fill differences under an explicit five-part budget; v2-paper/v4
  and v3/v4-paper/v5 backtest account differences use owning readers and separate
  five- or ten-field balance budgets. `--paper-execution-version 4` selects the
  shared-kernel paper stores. The v5 report additionally compares
  sale-day tax accrual, next-session debit, tax payable, spendable cash and cumulative tax against the verified
  backtest tax ledger. It requires the same issuer review, execution facts,
  governed bars, event terms and target weights, and rechecks consecutive
  paper state bindings. `--account-version 5` and
  `--paper-tax-review-json` select this route; v2 paper remains the default for
  the v4 account route, and v3 paper remains the default for v5.
  Differences are deterministic simulation diagnostics, not quality approval.
- `scripts/evaluate_portfolio_exposures.py`, `evaluation/exposures.py`:
  read-only actual-holdings concentration, industry and prior-turnover
  diagnostics for a reviewed v3/v4/v5 backtest. V5 subtracts unpaid dividend
  tax from spendable cash and reports its weight separately.
- `scripts/evaluate_return_attribution.py`, `evaluation/attribution.py`:
  read-only security, industry and execution-cost attribution from a reviewed
  v3/v4/v5 backtest, reconciled to each day's NAV change. V5 separates tax
  accrual from the following session's cash debit.
- `scripts/publish_nav_attribution.py`, `evaluation/attribution_store.py`, and
  `backtest_nav_attribution.v1.json` / `.v2.json`: immutable content-addressed diagnostic
  report of the same accounting attribution; reads re-evaluate the reviewed
  source result and reject any changed or unreconcilable input.
- `scripts/screen_factors.py`, `evaluation/factor_screening.py`, and
  `factor_screen_report.v1.json`: read-only per-factor daily IC/RankIC stability,
  daily cross-sectional Spearman collinearity, and top-N membership turnover
  proxy over explicitly bound factor, label and calendar generations; an
  optional reviewed v3 config adds a bounded fee/slippage/impact cost proxy.
- `scripts/build_tushare_factor_candidates.py`,
  `models/tushare_factor_candidates.py`, and
  `tushare_factor_candidate.v1.json`: immutable diagnostic candidates derived
  from exact-date `daily_basic` and `moneyflow` snapshots, with canonical
  calendar and raw snapshot lineage.
- `scripts/build_tushare_financial_candidates.py`,
  `models/tushare_financial_candidates.py`, and
  `tushare_financial_factor_candidate.v1.json`: immutable diagnostic profit
  cash conversion, same-quarter revenue growth and debt/assets candidates
  from per-security income, cashflow and balancesheet snapshots.
- `scripts/screen_tushare_financial_candidates.py`,
  `evaluation/tushare_financial_screening.py`, and
  `tushare_financial_candidate_screen_report.v1.json`: bind one verified
  candidate generation to published labels and compute IC, RankIC, HAC,
  collinearity and turnover diagnostics.
- `scripts/screen_tushare_factor_candidates.py` and
  `evaluation/tushare_factor_screening.py`: recompute the existing IC/RankIC,
  HAC, collinearity and turnover diagnostics over one candidate bundle and a
  published label generation. A reviewed v3 cost config is optional for the
  report and required by the starter selection policy.
- `scripts/select_factor_candidates.py`,
  `evaluation/factor_screening.py::select_factor_candidates`, and
  `factor_selection_shortlist.v1.json`: apply a JSON-configured validation-only
  filter, direction adjustment, collinearity de-duplication and candidate cap.
  It does not modify reviewed factor definitions or authorize model use.
- `scripts/audit_label_design.py`, `evaluation/label_audit.py`: read-only
  comparison of a published close label with the next-open entry and later
  open exit on the same raw bars and an independently bound governed calendar;
  the baseline audit is documented in
  [`trading-grade-label-audit.md`](../trading-grade-label-audit.md).
- `scripts/archive_trading_experiment.py`, `evaluation/experiment_archive.py`,
  `trading_experiment_archive.v1.json`: immutable experiment names and evidence
  index over a passed research run, source-bound telemetry, an environment
  receipt and a recomputable paired evaluation.

## Label Design Audit

`build_label_sets.py` requires both a checksum-verified `stock_basic(D)` snapshot
and a `BacktestMarketDatasetStore` calendar binding. Its calendar-based 2.0.0
label uses the exact fifth governed session after the decision date; it publishes
a null label if any instrument bar is missing from the six-session path. This
prevents a suspension gap from stretching a nominal five-session horizon. The
eligibility flags exclude suspended sessions, listing ages under 60 calendar
days, closes equal to the canonical raw limit prices, and sessions on or after
the effective delisting date. The adjusted-price input checksum includes all
derived eligibility flags, and the label manifest binds the listing-date map
generation, delisting snapshot and calendar identities. A current delisting
snapshot still does not
certify the historical PIT membership universe.

`audit_label_design.py` requires the independent `BacktestMarketDatasetStore`
calendar generation and byte checksum in addition to raw bars and the published
label. `--calendar-root` may point to a separate owning store; it defaults to
`--bars-root` for co-located stores. Readback verifies the calendar manifest
digest, data checksum and content generation; raw partition dates in the requested
window must exactly equal the governed sessions. For every non-null label, all
instrument bars from decision session through the fifth governed future session
must exist. Label and execution
legs are then aligned by calendar offsets (`T+1`, `T+5`, `T+6`), not by shifting
whatever rows happened to survive for each instrument. This rejects both a
missing whole-market partition and a security-specific hole that would stretch
the nominal five-session horizon.

Get `generation_id` and `data_checksum_sha256` from the
`publish_backtest_calendar.py` report, and pass the same calendar store used at
publication as `--calendar-root`. The audit window endpoints must be actual
governed sessions, then run:

```sh
.venv/bin/python scripts/audit_label_design.py \
  --bars-root <market-data-root> --label-root <label-store> \
  --calendar-root <independent-calendar-store> \
  --label-generation <label-generation> --start <YYYY-MM-DD> --end <YYYY-MM-DD> \
  --calendar-generation-id <calendar-generation> \
  --calendar-checksum <calendar-data-checksum>
```

The report is a version 2 read-only diagnostic. The historical v1 baseline
evidence remains unchanged; this strengthened auditor does not retroactively
certify its old window.

For canonical-v2 inputs, the audit uses `read_canonical_partition` to verify each
bound quality report. It reads every raw session in the window, then recalculates
price legs only for instruments in the published label set. A missing factor on
an unselected security cannot invalidate the selected label set; a missing or
changed source partition still refuses the audit.

## Experiment Archive

`archive_trading_experiment.py` accepts an existing research result, costed
paired evaluation, passed attempt telemetry, saved `research_environment.py`
receipt, and explicit limitation statements. It creates the name
`<universe>-<oos-start>-<oos-end>-<protocol>-<model>-<variant>` from six validated
components. The output is `<archive-root>/experiments/<name>/manifest.json`.
An identical retry is idempotent after readback; the same name with different
evidence is refused. A source change prevents readback instead of silently
retaining a stale conclusion.

Publication and every read check the request/result owning ledgers, require
matching nonzero source/lock digests and a passed attempt with the same saved
environment, then read the reviewed strategy backtest/config. The evaluation
report recomputes metrics from its archived tables; the index separately
re-runs the paired strategy/benchmark source comparison and requires exact daily
rows and economic bindings. OOS endpoints must equal the evaluation endpoints
and fit the request window; when a test split is declared they must fit it too.
External review checksums from the research result and both paired backtest
results/configs are retained as references; the paired reviews are verified by
their owning readers. This is
diagnostic evidence and never a new quality decision.

The source environment receipt commits to its historical source-file inventory,
but the archive does not reconstruct those old file bytes. It also does not
re-read prediction/label sources used by an IC evaluation, establish a year of
OOS coverage, prove PIT universe completeness, or copy every external review
payload. Those limits are encoded in `verification_scope`. The archive itself
has a self-checksum and immutable publisher path; it is not externally signed,
so a party with direct write access can alter a limitation and recompute the
self-checksum. It is therefore not a production approval or tamper-proof vault.
The current checksum also covers the complete telemetry record and absolute
source locations, including wall-clock times and data-root paths. The maintainer
confirmed this design: the archive identifies one run's evidence, so equivalent
experiments from another run or machine have different checksums and cannot
replace an existing same-name archive. Stable cross-run experiment identity
would require a separate versioned design.

## Linear and LightGBM Comparison

`compare_training_models.py` reads both passed research results and their saved
requests. The baseline must use `qlib_linear`, and the candidate must use
`qlib_lightgbm`. Both must resolve to dataset manifests whose feature order,
factor and label lineage, PIT universe, preprocessing, split, row count, logical
fingerprint and data checksum match. Each dataset is also read through
`DatasetWriter` so the comparison verifies its Parquet payload. The requested
date window must lie inside the shared test split. Each result's backtest must
match its request's reviewed config; `paired_backtest_inputs` then checks cost,
execution, calendar, prices, universe, corporate actions, suspensions, facts,
capital and risk constraints before producing daily candidate-minus-baseline
returns.

```sh
.venv/bin/python scripts/compare_training_models.py \
  --data-root <research-store> \
  --baseline-result-generation <linear-result> \
  --baseline-result-digest <linear-result-digest> \
  --candidate-result-generation <lightgbm-result> \
  --candidate-result-digest <lightgbm-result-digest> \
  --start <test-start> --end <test-end> --output-root <evaluation-store>
```

An optional governed `--market-regime-root` / `--market-regime-generation`
pair supplies a published `up`/`down`/`sideways` map for every evaluated
session. Legacy `--regimes-json` remains available for synthetic callers. The
report binds the map generation, checksum, classification and source bindings.
Its `strategy` side is the LightGBM candidate and its `benchmark` side is the
linear baseline, so excess and information-ratio fields are
candidate-minus-baseline. `one_year_oos_met` is only a duration check. The
report neither proves unseen-OOS status nor authorizes model promotion. The
LightGBM selection store durably reserves one one-to-three-candidate validation
budget per dataset generation, so retries and concurrent runs cannot spend that
dataset's validation budget again. A global alpha-spending cap across unrelated
dataset generations would need a maintainer-frozen program identifier and cap;
it is not part of this diagnostic protocol and no current report claims one.

The same-dataset 2022–2023 v3 neutralized diagnostic followed the predictive-only
comparison path rather than a costed backtest. It used 244 test sessions and
1,089,775 matched prediction/label pairs. Mean daily RankIC was 0.026756 for Qlib
linear and 0.021018 for LightGBM; the paired HAC lag-4 difference was -0.005738
(t-statistic -0.565). The report is
`data/trading-grade-history/reports/history-annual-neutralized-v3-predictive-pair-v2-20261129.json`.
It preserves same-test keys and both prediction checksums, but has neither costed
execution nor historical PIT certification and cannot authorize replacement of
the linear baseline.

The subsequent costed annual comparison reused the same neutralized targets and
the v5 domestic-individual cost/tax/execution bindings. LightGBM returned
-4.8879% cumulatively (annualized -4.9453%, Sharpe -0.1970, maximum drawdown
21.3492%); linear returned -8.0464% (annualized -8.1393%, Sharpe -0.2943,
maximum drawdown 21.7813%). The paired LightGBM-minus-linear annualized excess
was +3.1940% with IR 0.1718, but its 2023-only excess was -2.8089% with IR
-0.2353. The same-cost equal-weight account returned -0.5069%; LightGBM trailed
it by 4.4323% annualized with IR -0.1689, and linear trailed by 7.6263% with IR
-0.2709. The reports are diagnostic, use a monthly membership approximation,
and do not certify historical PIT or authorize model replacement.

NAV attribution then bound the same 424-session, industry-only exposure
projection (`2053a1d8…`) and reconciled all 249 sessions to the published
results. Linear attribution `77eb39dd…` classified 232 industries with zero
unclassified PnL and reconciled the ¥196 dividend tax; LightGBM attribution
`a297f16d…` classified 313 industries with ¥-293.21 unclassified PnL and
reconciled ¥548.54 tax. The implementation now scopes a wider exposure panel to
the attribution calendar before applying it; rows outside the window are ignored
while missing in-window keys remain fail closed. Both reports retain
`reviewed_exposure_panel_not_historical_pit_verified`.

The repository stress protocol then replayed commission ×2, slippage ×2, fill
rate ×0.5 and capital 1m/10m/100m under the same 95% fill and zero-risk-breach
policy. LightGBM satisfies the policy only at CNY 1m (fill 99.93%, zero
breaches); at CNY 10m it fills 99.54% with 24 breach sessions, and at CNY 100m
it fills 74.70% with seven breaches and 14 unpriced orders. Linear already has
two breach sessions at the CNY 1m baseline and therefore fails every tested
capital tier; its CNY 10m/100m fills are 99.47%/87.59% with 44/34 breaches.
Double commission lowers cumulative return to -11.2850% for LightGBM and
-14.9718% for linear; double slippage produces -7.2886%/-10.9778%. The reports
explicitly set
`market_capacity_certified=false`; this is a tested-grid diagnostic, not a
market-capacity certification.

The original complete-member benchmark refused market-cap and industry-neutral
construction at `000045.XSHE`: it was an eligible 2022-12-22 constituent, but
had no 2022-12-21 `daily_basic` or `daily` row, had an explicit `suspend_d(S)`
record, and had no effective industry interval for the decision date. The
approved `listwise_exclude` mode omits only members without the required control,
renormalizes the remaining population, and records every key and reason. It never
carries a stale value, guesses an industry, or treats `UNKNOWN` as a real sector.

The v2 panels from that first run excluded 5,500 control-missing member-sessions
(+2.3837% market-cap, -0.2801% industry-neutral) and remain readable as historical
evidence. They do not distinguish a missing control from a member that could not
be executed. V3 therefore computes tradeability on the next governed execution
session and records `suspended_on_execution` or `missing_execution_facts` before
renormalizing. The manifest binds both source panels and stores both exclusion
families in the same per-day coverage ledger.

For the repaired-252 v5 diagnostics, each v3 panel started with 1,107,723
member-sessions across 244 decision partitions. Equal weight excluded 1,153
suspended members and produced cumulative -0.5108%. Market-cap and
industry-neutral excluded 4,661 missing controls plus the same 1,153 suspended
members, retained 1,101,909 weights, and produced +2.5785% and -0.1249%,
respectively. Linear's annualized excess/IR was -11.0342%/-0.4493 versus equal
weight, -14.1235%/-0.6010 versus market cap and -11.4201%/-0.4906 versus industry
neutral. LightGBM's corresponding values were -5.6610%/-0.2443,
-8.7504%/-0.4306 and -6.0469%/-0.2873. All six strategy-versus-benchmark reports
passed immutable publication/readback. These are research diagnostic baselines,
not official index replication and not formal OOS approval.

The governed market-state producer then classified all 252 evaluation sessions
from the prior/current canonical adjusted-close cross-section with a fixed
0.2% sideways band and a minimum of 1,000 matched instruments. The real mapping
contains 88 `up`, 116 `down` and 48 `sideways` sessions; paired counts range
from 4,621 to 5,326. Its generation is `b4b4beae…`. The linear-versus-LightGBM
regime IR was -1.4936 in down sessions, +1.0590 in sideways sessions and
+0.5415 in up sessions, so the candidate's overall -0.3250 IR masks strong
state dependence. All six benchmark comparisons were republished with
`regime_coverage=all_three` and immutable source bindings. Group annualization
uses non-contiguous diagnostic observations and is not a separately executable
strategy.

## Benchmark Weight Construction

`build_benchmark_weight_partitions` accepts one row per `(date, instrument)` in
the already resolved point-in-time membership set. Equal weight divides each
session's budget across its members; market-cap weighting normalizes the
provided positive finite capitalization values; industry-neutral weighting
gives each represented industry an equal budget, then divides that budget
equally among its members. Membership may change by session. The default
`require_complete` mode fails on any missing capitalization or industry.

`build_benchmark_weight_partitions_with_coverage(...,
coverage_policy="listwise_exclude")` is the separately selected disclosure path.
Without tradeability input it preserves v2 behavior: missing or null control
values create canonical per-session exclusion rows, and industry `UNKNOWN`
receives its own `unknown_industry` reason. Supplying tradeability input publishes
v3 and accepts only `missing_execution_facts` and `suspended_on_execution` as its
additional reasons. Present negative, zero, non-finite or non-numeric
capitalization, non-string industry values, duplicate keys and an empty
post-exclusion population still fail. Both v2 and v3 manifests bind the exact
membership-panel checksum, per-day exclusions, counts and
`disclosure_checksum_sha256`; v3 additionally binds execution-facts and suspension
identities. On read they prove that
`weighted instruments + excluded instruments == PIT membership`; v1 keeps the
stricter exact-coverage rule and remains readable.

`read_pit_benchmark_membership` builds that membership panel from the governed
calendar window and `IndexMembershipStore.as_of`, verifies the complete snapshot
set before returning rows, and retains snapshot generations, manifest digests,
and member checksums. The store declares `monthly_approximation` precision; the
reader preserves and does not strengthen that limitation. `BenchmarkWeightStore`
adds immutable content/readback identity for the derived panel. The benchmark
publisher reuses the strategy's approved v3, v4 or v5 config and rebalance dates,
requires the benchmark constituents to fit the same configured universe, applies
the same period-wide corporate-action exclusions for v3; v4/v5 apply the reviewed
dividend event ledger and exclude only rights-issue instruments. V5 additionally
requires `--tax-review-json` matching the strategy config and passes that issuer
review to the benchmark account. It executes
through `BacktestEngine` before publishing a reviewed result of the matching
version. For a continuous walk-forward result, `--walk-forward-root` verifies
the matching receipt and replays its terminal-liquidation attempt under the same
engine guard. The benchmark's v4/v5 completion flag also requires zero terminal
cash and stock receivables, and v5 requires zero tax payable. A v4/v5 retry
compares the corporate-action ledger; v5 also compares the tax ledger.

Example for an already published strategy result and reviewed execution inputs:

```sh
.venv/bin/python scripts/run_benchmark_backtest.py \
  --data-root <strategy-store> --benchmark-root <benchmark-store> \
  --membership-root <pit-membership-store> \
  --strategy-result-generation <reviewed-v3-result-generation> \
  --scheme equal_weight --quality-decisions-json <review-decisions.json>
```

For a continuous walk-forward result, also pass
`--walk-forward-root <continuous-receipt-store>`. Market-cap and industry-neutral schemes additionally
require `--exposure-root` and `--exposure-generation` for a reviewed PIT exposure
panel. A v5 strategy additionally needs `--tax-review-json <reviewed-issuer-tax-input.json>`.
The command publishes a weight panel and a separate reviewed backtest result
of the matching version; neither publication establishes historical source completeness.

The returned `{decision_date: [instrument, weight]}` frames can be passed to
`BacktestEngine.run`; the CLI performs that replay under the same reviewed config,
costs, price/calendar bindings, and execution rules as the strategy result it
names. The publisher does not fetch or approve sources: it requires owning PIT
membership and exposure readers. It records the membership source's monthly
precision and does not certify historical completeness. Market-cap/industry
publication additionally requires a reviewed PIT exposure panel; the newly added
factor-exposure review family has an active, trust-anchor-pinned policy; a real
historical PIT exposure panel remains unavailable until its source is approved.

Archive example (all inputs must already be published):

```sh
.venv/bin/python scripts/archive_trading_experiment.py \
  --data-root <strategy-store> --benchmark-root <benchmark-store> \
  --evaluation-root <diagnostic-store> --archive-root <archive-store> \
  --result-generation <research-result-id> --result-digest <research-result-digest> \
  --evaluation-generation <evaluation-id> --telemetry-path <attempt.json> \
  --environment-json <environment.json> --limitations-json <limitations.json> \
  --universe all-a --oos-start 2025-01-02 --oos-end 2025-12-31 \
  --protocol single --model qlib_linear --variant baseline
```

`--model` must equal the reviewed request's algorithm. `--limitations-json`
contains a nonempty JSON array of statements. Exit status is 0 for `archived`
and 2 for `archive_rejected`.

## Evaluation Report

Example (all inputs must already be published):

```sh
.venv/bin/python scripts/evaluate_training.py \
  --strategy-root <strategy-store> --strategy-result <generation> \
  --benchmark-root <benchmark-store> --benchmark-result <generation> \
  --start 2025-01-02 --end 2025-12-31 --output-root <diagnostic-store>
```

The start and end are mandatory session dates, not inferred from a result's
valuation window. Optional governed `--market-regime-root` and
`--market-regime-generation` options bind an exact published session-to-state
mapping; missing/extra dates or unknown states fail closed. Legacy
`--regimes-json` is retained for synthetic callers and is labelled as
caller-supplied. The producer never infers a state from future returns; its
state at `t` uses only sessions `t-1` and `t`. A partial set of the three states
is reported as partial, and the governed v1 producer refuses to publish one.

For IC also supply all four options: `--prediction-root`,
`--prediction-bindings-json`, `--label-root`, `--label-generation`. Prediction
bindings are a JSON array of `{generation_id, decision_date}`. The CLI loads every
prediction through `PredictionBuilder.read`, verifies its unique reviewed input
dataset manifest, checks that the label generation matches the dataset, and
restricts prediction dates to the dataset's declared test split. Each dataset's
manifest digest and split policy are retained. The evaluator checks this
**declared** inference-dataset lineage; it does not re-train the artifact or prove
that the earlier fitting process respected those splits. Dataset feature
payloads are not reloaded and are not claimed reverified. Lower-better scores
are negated with the original score semantics recorded. Labels come through
`LabelStore.read_frame`, which verifies their row checksum.

Exit status is 0 for `diagnostic_published`, 2 for `evaluation_rejected`. A report
with insufficient IC observations may still publish an explicit undefined
statistic; publication is not proof of a passing trading experiment.

## Actual portfolio exposures

`evaluate_portfolio_exposures.py` reads a reviewed v3/v4/v5 backtest/config and its
checksum-verified fills/equity, raw `bars_daily/v2` partition set and bound
pre-open execution facts. It reconstructs shares from actual fills, carries the
last close over a missing suspended bar, and requires daily marked positions to
equal the reviewed equity curve's holdings value. It rejects an oversell,
unusable held close, extra session or accounting mismatch.

For each session the diagnostic reports maximum single-name weight, squared
weight concentration (HHI), cash weight, industry weights and maximum industry
weight. Classifications come from that session's bound pre-open execution
facts; any null industry contributes to `unclassified_weight`. The liquidity
proxy is the largest position value divided by the prior session's raw close
times volume. A missing or unusable previous bar contributes to
`unknown_liquidity_weight`; it is never filled with a later volume. These are
actual end-of-day holdings, not target-only allocations. Market-cap exposure
remains explicitly unavailable until a governed historical market-cap source
exists. Industry facts themselves still need historical-source approval and
the report is diagnostic, not an exposure-limit approval.
For v5, the reader also verifies gross cash minus the terminal sale-day tax
payable equals spendable cash and that NAV includes the tax liability once.
Its `cash_weight` uses spendable cash; `gross_cash_weight` and
`dividend_tax_payable_weight` retain the separate components. The v5 report
binds the issuer tax review through the reviewed backtest config.
For valuation, an unusable or absent current close may carry forward the prior
close only when the bound execution facts mark that instrument suspended; an
unusable close for a tradable holding is rejected. This matches the v3 engine's
marking rule and still requires reconstructed holdings value to reconcile.
The scan retains price and industry lookups only for instruments referenced by
the reviewed fill table, while still checking full session coverage.

```sh
.venv/bin/python scripts/evaluate_portfolio_exposures.py \
  --backtest-root <reviewed-v3-v4-or-v5-store> --backtest-generation <result-id>
```

## NAV attribution

`evaluate_return_attribution.py` reads the reviewed v3/v4/v5 result and config,
checksum-verified raw prices, and bound execution facts through their owning
stores. It reconstructs actual end-of-day shares and v4 cash/stock receivables
from the reviewed fills and company-action ledger. Every session checks the
cash movement, the sum of security contributions against the NAV change, the
gross price and entitlement PnL plus execution/fee drag against that change,
the industry split, and the published daily return. The published result's
commission, stamp-duty, slippage and impact totals are checked as well. Cash
payment transfers value from a receivable to available cash; stock listing
transfers value from a claim to shares, without creating a second profit.
For v5, a bound tax ledger records sale-day accrual by security and the next
session's cash debit. NAV and security PnL include the accrual once; the debit
is checked against the prior payable and creates no additional loss. A missing,
reordered or inconsistent tax event fails closed. The reader checks total tax
and terminal payable against the reviewed result summary.

The report gives per-session and whole-window security PnL, industry PnL,
unclassified industry PnL, cash settlement and ending claim values, and a cost
breakdown. By default industry uses each session's source-declared execution
fact category. A caller may bind an owned `factor_exposure_panel_v1` generation
and store root; the panel's industry values then replace fact categories for
matching keys, while missing panel keys remain explicitly unclassified. This
still does not prove the historical provider vintage was point-in-time
available. This is accounting attribution, not a causal factor model: there is
no governed historical market-cap/style attribution yet. The existing
evaluation CLI is read-only. The separate publisher writes a versioned, content-addressed
diagnostic manifest under `backtest_nav_attributions/generation=<id>` after
recomputing the reviewed input. It binds the backtest, config, raw prices,
execution facts, v4/v5 action panel if applicable, v5 issuer tax review,
optional exposure panel and store root, code fingerprint and lockfile. V5 uses
attribution record version 2 with explicit tax fields; an attributed industry
panel uses version 3, which adds that source binding. Existing v1/v2 reports
remain readable with their original semantics.
Publication checks the staged manifest before atomic rename; the CLI does not
re-run the full source calculation immediately afterward. A repeated
publication with the same identity returns the existing manifest. The reader
checks the manifest identity, exact session window and every recomputed daily
and summary field against the owning source readers. The report has no quality
authorization, and its industry and market-cap/style status remains unverified.
Missing, tampered or unreconcilable inputs are rejected with exit status 2.

```sh
.venv/bin/python scripts/evaluate_return_attribution.py \
  --backtest-root <reviewed-v3-v4-or-v5-store> --backtest-generation <result-id> \
  [--factor-exposure-root <exposure-store> \
   --factor-exposure-generation-id <industry-panel-id>]

.venv/bin/python scripts/publish_nav_attribution.py \
  --backtest-root <reviewed-v3-v4-or-v5-store> --backtest-generation <result-id> \
  --report-root <diagnostic-report-store> --project-root <repository-root> \
  [--factor-exposure-root <exposure-store> \
   --factor-exposure-generation-id <industry-panel-id>]
```

`tests/test_nav_attribution_store.py` uses actual published v3/v4/v5 stores to
verify idempotent publication, CLI publication, source recomputation, changed
report content, corrupted source bytes and governed symlink handling. It does
not certify historical PIT industry, a full-year run or a live paper account.

## Paper/backtest fill reconciliation

`reconcile_paper_backtest.py` reads the reviewed v3 backtest result/config, its
published target weights and calendar, and the reviewed paper config, order plan
and execution result. The paper decision date must have exactly one matching
backtest target-weight generation/digest and its execution date must be the next
session in the backtest calendar. A target-weight store at another root can be
supplied with `--target-root`. Any mismatched paper result/plan/config binding,
missing or tampered input, duplicate order key or malformed quantity/price/fee
is rejected.

The mandatory `--budget-json` object has `maximum_unmatched_orders`,
`maximum_requested_quantity_gap`, `maximum_filled_quantity_gap`,
`maximum_execution_price_gap_bps` and `maximum_fee_gap_cny`, all nonnegative.
The comparison keys each order by instrument and side. Requested and filled
quantity gaps and fees are summed; price gap is the maximum absolute bps
difference between filled paper price and filled backtest net execution price.
An order missing on one side is counted even when both fill quantities are zero.
The CLI prints `diagnostic_ready` with `within_declared_budget`,
`exceeds_declared_budget` or `no_orders_to_compare` for an empty day; it returns
status 2 only when inputs are invalid.
This is a transient diagnostic with source bindings, not a published quality
decision or a live-fill attestation. The two engines use different fill and
cost assumptions; a budget pass alone does not establish matching economics.

For a complete backtest window, pass `--paper-generations-json` instead of
`--paper-generation`. This file is a JSON array of paper result IDs; order does
not matter. The comparator requires one unique paper result for every published
backtest target-weight decision date, verifies each T+1 session and refuses
backtest fills outside those decision/execution pairs. It reads a v3 result
and calendar once, groups fills by decision/execution pair, then reports each
day plus aggregate unmatched orders, share gaps, maximum price gap and total
fee gap. The same five thresholds apply to the **aggregate**. It lists days
without orders and returns `no_orders_to_compare` if the whole window has no
orders. Coverage is over the published backtest decisions; it does not prove
the historical PIT universe or that a year of OOS data exists.

Example:

```sh
.venv/bin/python scripts/reconcile_paper_backtest.py \
  --backtest-root <backtest-store> --backtest-generation <v3-result-id> \
  --paper-root <paper-store> --paper-generation <paper-result-id> \
  --budget-json <five-thresholds.json>
```

Window example: replace `--paper-generation <paper-result-id>` with
`--paper-generations-json <paper-result-ids.json>`.

For a v4 backtest and continuous v2 paper chain, use
`--paper-pairs-json` with one `{ "execution_result_generation_id": "...",
"paper_portfolio_state_generation_id": "..." }` object per decision date,
plus `--paper-action-root`, `--paper-market-root` and
`--account-budget-json`. The last file must declare nonnegative maxima for
`maximum_cash_gap`, `maximum_cash_receivable_cny_gap`,
`maximum_stock_receivable_value_cny_gap`, `maximum_holdings_value_cny_gap`
and `maximum_portfolio_value_cny_gap`. The existing `--budget-json` still
governs aggregate fill differences. The comparator reads the signed v4
backtest and each v2 result/state ancestor through their owning stores,
requires every backtest target decision exactly once, checks the next
execution session, an unbroken paper state chain, target-weight identity,
common empty opening account,
company-action model, and relevant dividend/rights/special/same-day-resolution
review rows, including the special source-document SHA-256 and, for a v4 event
panel, the resolution-review document digest. It reports each
execution day's fills and the five account balances, plus maximum account
gaps. A numeric budget pass is only a deterministic simulation diagnostic;
the comparator checks that paper bars name the backtest's exact canonical
generation/checksum per session, but it does not equate fee and fill models.
Legacy v2 paper reserves explicit fees and fills all-or-none, while the
backtest clips at execution and supports liquidity/impact; those differences
remain explicit in the report. Historical PIT quality still requires separate
evidence.

`--account-version 5` selects the v3 paper stores, the v5 tax ledger and ten
account budgets. It requires the same tax-review binding, execution-facts
binding and corporate-action model as the backtest and reports cumulative tax,
sale-day accrual, next-session debit and spendable cash alongside NAV fields.
Add `--paper-execution-version 4` to select the shared-kernel v4 stores. V4
plans from decision-close NAV before execution-day action settlement, executes
at the next open through the same fee, slippage, impact, participation, partial
fill and cash-clipping arithmetic as the backtest, and binds four independent
owning stores. This route can use zero order, quantity and price budgets; only
cent-scale aggregate fee/account fields retain a numerical tolerance.
`--read-cache` is an opt-in process-local optimization that validates each
immutable record once, indexes generation paths once plus new publications,
and keeps tax-review revisions in the cache key. It does not relax tamper,
lineage, signature or account checks.

```sh
.venv/bin/python scripts/reconcile_paper_backtest.py \
  --backtest-root <v5-backtest-store> --backtest-generation <result-id> \
  --paper-root <paper-store> --paper-pairs-json <result-state-pairs.json> \
  --paper-action-root <action-store> --paper-market-root <market-store> \
  --target-root <target-store> --budget-json <fill-budget.json> \
  --account-budget-json <account-budget.json> --account-version 5 \
  --paper-execution-version 4 --paper-tax-review-json <tax-review.json>
```

## Comparable Backtest Inputs

Both results are read through `BacktestResultStore` with artifact checksum checks.
The evaluator also verifies manifest generation/digest, signed result and config
reviews, and result/config period and price-source lineage. Comparison refuses a
difference in contract/schema version, window, initial capital, cost model,
execution model, limit rules, calendar, price source, universe snapshot,
corporate actions, suspension, v3 execution-facts or risk bindings. V3 facts
are read and verified through their owning store. Calendars must match exactly;
evaluation never silently uses an inner join. A benchmark must therefore be an
executed, costed portfolio, not a frictionless index-return column.

This verifies shared input bindings, not historical completeness of those inputs.
The report explicitly leaves PIT completeness and complete OOS-process
attestation unverified. Equal-weight, market-cap and industry-neutral benchmark
construction and historical onboarding remain separate work in the plan.

## Metric Semantics

Return inputs are daily **net** strategy and benchmark returns from the published
artifacts. Annualization uses 252 sessions. The report includes:

- strategy/benchmark compounded and annualized returns;
- annualized excess as strategy CAGR minus benchmark CAGR, and a separately named
  relative-wealth annualized return;
- information ratio from arithmetic daily active returns with sample standard
  deviation, plus annualized tracking error;
- full-period win rate and holding-interval win rate separately; a holding
  interval has current/prior valuation inventory or a filled trade, so a final
  liquidation/cost day counts even when ending in cash;
- mean/total executed turnover;
- maximum drawdown from initial capital before the first return, the associated
  peak/trough/recovery dates, recovery in sessions and longest underwater period;
- yearly and supplied-regime breakdowns. Each group compounds its selected
  observations and resets the drawdown origin to one; noncontiguous regime
  groups are diagnostics, not separately executable strategies.

Zero holding days, single observations and zero active-return variance produce
`null` for undefined rates/ratios. Non-finite data, returns at/below -100%,
negative turnover, duplicate dates and arithmetic overflow are rejected rather
than written as NaN or Infinity. These are new evaluation semantics and do not
rewrite the historical backtest-v1/v2 summaries.

IC is the daily cross-sectional Pearson correlation; RankIC uses average ranks
for ties. There must be at least three complete pairs and nonconstant scores and
labels per session. Missing label keys, null labels, empty forecast dates and
constant cross-sections are counted explicitly. The summary treats sessions,
not instrument rows, as its sampling units.

Mean IC uncertainty uses Bartlett Newey-West HAC without a finite-sample
multiplier. For centered session scores `u`, the sandwich numerator is
`sum(u²) + 2 sum_l (1-l/(L+1)) sum_t u_t u_(t-l)` and the mean variance divides
by the square of valid-session count. `L` must be at least label horizon minus
one; `--hac-lags` can increase it. Missing cross-sections keep their trading
calendar positions with zero estimating equations, rather than turning distant
observations into adjacent ones. Insufficient observations and zero variance
are explicitly reported; no normal p-value is asserted. The effective-session
diagnostic is capped at valid-session count. The equally spaced time-series and
Bartlett-kernel basis is documented by the
[statsmodels HAC reference](https://www.statsmodels.org/v0.14.3/generated/statsmodels.stats.sandwich_covariance.cov_hac.html).
No statsmodels dependency was added; hand-calculated covariance and missing-day
fixtures exercise the implemented formula.
`evaluate_returns` reports return, drawdown, active-return and turnover metrics;
it does not provide Sharpe or annualized volatility, which remain in the engine
summary. The public HAC helper accepts numeric values or `None` and returns a
typed contract error for malformed input.

## Persistence and Failure Behavior

Layout: `<output-root>/research_evaluations/generation=<sha256>/manifest.json`,
with `daily.parquet` and, when IC is requested, `predictions.parquet` and
`labels.parquet`. The manifest binds the protocol, original input bindings,
artifact checksums/shapes, all metrics and the diagnostic-only publication scope.
All inputs needed to recompute the reported metrics are archived.

Publication takes an advisory lock, stages and re-reads artifacts, recomputes
metrics, fsyncs and renames. Identical publication is idempotent only after the
existing report verifies; changed or tampered reports are never overwritten.
Interrupted writes clean up staging directories. On every read the store checks
schema, content identity, exact artifact set and filenames, checksums and shapes,
then recomputes all metrics. Even a forged metric with a recomputed manifest
identity is rejected if it disagrees with archived tables. The common in-store
symlink guard protects report paths, artifacts and lock; a symlinked ancestor or
store-root alias is supported.

## Verification and Remaining Scope

For the v5 backtest/v3 paper account comparison, the worktree based on
`ad54efe12236e0713cde948266c6a9698469b693` passed
`.venv/bin/python -m pytest tests/test_paper_v5_reconciliation.py tests/test_paper_v4_reconciliation.py -q --tb=short`
with 7 passed, and `.venv/bin/python -m pytest` with 1,989 passed,
43 skipped and 389 warnings (371.90 seconds). These checks use synthetic
owning-store artifacts and test review keys. They do not establish a real
annual account comparison or release certification.

The factor screening CLI reads one published factor partition per trading
session, a published label generation and a whole-window published calendar.
It checks the calendar checksum/content generation and consistent factor
schemas, then binds partition, label, calendar, source and lock provenance into
`factor_screen_report.v1`. Each feature gets daily Pearson IC and RankIC,
positive RankIC frequency, and a HAC t-statistic that enforces at least the
label horizon as its overlap lag. Pairwise collinearity is the mean absolute
session-level Spearman correlation over joint observations. The turnover value
is a half-L1 top-N equal-weight membership change proxy; absent dates break the
transition. When supplied, a reviewed v3 config is read back with its signed
quality receipt and identity verified. The bps estimate applies proportional
commission to both sides, stamp duty to sells, slippage to both sides, and the
configured impact at the maximum participation allowed by the config. It
deliberately omits minimum commission, actual fills, turnover/position limits,
prices, board lots and capacity; it is a rough comparison proxy, not modeled
trading cost. Without that config, cost fields remain null. The contract says
`diagnostic_only_no_factor_selection` and
the publisher never overwrites an existing report. These screens do not infer
factor direction or auto-select/drop factors, establish incremental value, or
replace point-in-time data and out-of-sample testing.

### Tushare Candidate Factors and Validation Shortlist

`build_tushare_factor_candidates.py` consumes immutable exact-date
`daily_basic` and `moneyflow` responses plus the canonical `bars_daily/v2`
session partitions. For decision session T, it uses the previous governed
session's provider rows and records availability at T's 15:00 Shanghai close.
The manifest pins every raw generation/checksum/fetch timestamp and every
calendar generation/checksum, and the reader can re-verify those bindings
against the owning stores. The derived factors are earnings yield, book-to-price,
sales yield, TTM dividend yield, free-float turnover, volume ratio, net money
flow/market-cap, and large-order net flow/market-cap. The companion exposure
panel carries prior-session total market value and free-float turnover rate.
Provider units and each formula are included in the manifest.
With `--include-top-list`, candidate contract v2 also requires a whole-market,
exact-day `top_list(trade_date=...)` snapshot for every prior session. It adds
`dragon_tiger_listed`: one if the security appears at least once on the previous
session's Dragon Tiger list, zero otherwise. Multiple listing reasons for the
same security count once. A filtered query, missing day, off-day response or
blank listing reason or an empty response refuses construction. An empty provider
response cannot establish that no securities appeared on the list that day.
The v2 publisher and reader retain v1 bundle readability, verify all three raw
source generations and use the same diagnostic-only screening route. Tushare
documents `top_list` as a per-trading-day response with up to 10,000 rows;
the raw store refuses a response at that cap. See the
[Dragon Tiger endpoint](https://tushare.pro/document/2?doc_id=106).
Calendar discovery refuses symbolic links in the canonical partition root,
date directories, manifests and Parquet files. A matching `date=*` entry that
is not a directory is rejected rather than silently skipped.

These bundles always declare `strict_pit_eligible=false` and
`historical_vintage_verified=false`. The local historical snapshots were fetched
after the represented sessions; exact-date keys and a one-session lag do not
prove that the provider preserved the original values or that each historical
revision was visible then. The visibility mapping is a conservative research
assumption. Tushare documents `daily_basic` as updating between 15:00 and 17:00
and labels `dv_ttm` in percent and `total_mv` in 10k CNY; `moneyflow` reports
amounts in 10k CNY. See the [daily indicators endpoint](https://tushare.pro/document/2?doc_id=32)
and [money-flow endpoint](https://tushare.pro/document/2?doc_id=170). Historical
vintage verification and source approval are still required before any bundle
can be promoted to a production PIT panel.

The market-cap/liquidity Parquet is shaped for the existing
`publish_factor_exposure_panel.py` entry point. Promotion still requires a
maintainer-approved source reference and a passed external quality decision;
the source approval reference should cite the candidate generation. The existing
Research Chain then reads the reviewed `factor_exposure_panel.v1` through its
`feature_preprocessing.v2` binding and recomputes neutralization. Candidate
factor values remain in the diagnostic path until a reviewed factor definition
and a factor owning-store publication are available.

`screen_tushare_factor_candidates.py` binds the candidate bundle, published
labels, canonical sessions, source lineage and environment. It can also bind a
reviewed v3 backtest config for the same bounded turnover cost proxy as the
standard factor screener. Run it on the validation window only, then pass its
content-addressed report and a policy JSON to `select_factor_candidates.py`.
The starter policy at `config/factor-selection/tushare-candidate-policy.v1.json`
requires cost evidence, at least 60 valid RankIC sessions, 60 pairwise sessions,
minimum coverage and positive directional RankIC, caps the shortlist at three,
and de-duplicates by mean absolute daily Spearman correlation. If a configured
cost ceiling is present but no reviewed cost config was bound, the factor is
rejected for missing cost evidence. Direction values are research hypotheses
that must be fixed before inspecting the validation labels. The shortlist is
not a multiple-testing correction, does not prove incremental value, and does
not replace the held-out OOS comparison with existing factors.

`tests/test_tushare_factor_candidates.py` covers field/unit formulas, strict
previous-session joins, exposure availability normalization, missing-source
refusal, raw/calendar lineage re-verification, linked-calendar refusal,
staged readback, v1/v2 screen bindings, prior-day Dragon Tiger listing
deduplication, empty-response and filtered/off-day refusals, direction-adjusted selection, collinearity de-duplication and
insufficient correlation-history refusal. These test fixtures verify the
mechanisms, not provider historical vintages or strategy value.

On the 2026-11-21 uncommitted worktree based on HEAD
`9f6397a74005965726b7d9b88d085f1efaeae21f`, the v2 builder published
and the owning reader re-verified a local diagnostic bundle covering 264
previous-session joins, 1,444,793 factor rows and 792 raw snapshot bindings.
The Dragon Tiger marker is one on 18,579 rows. Its generation is
`6193d023d3f8afa9664e7b6d67907350962a69f5d6c8014d81eaf09d290d1ca0`;
the generated Parquet remains under gitignored local data. This window was
already used for model comparison, and the raw snapshots lack historical
provider vintages, so this result does not establish independent validation or
strict PIT eligibility.
The same bundle was screened against the previously published five-session
labels: the diagnostic report `743db89ed1ab994d454ea773dad27fdf71a3467db3d65127f124b17195de1817`
contains 2,376 daily rows and 36 pairwise comparisons. The Dragon Tiger
marker had mean RankIC about -0.0296 on this already-observed window; no
reviewed turnover-cost config was bound, so no cost-qualified shortlist or
promotion follows. The first full-size screen was interrupted after its
repeated full-panel date masks were sampled in pandas scalar comparison;
`screen_factor_panel` now partitions the factor frame by date once for
turnover and pairwise correlation. A pre-change synthetic report and the new
result have identical content hash, and the shared screener tests pass.

### Financial statement candidates

`build_tushare_financial_candidates.py` takes explicit per-security raw
`income`, `cashflow` and `balancesheet` generations and a governed canonical
calendar window. The builder reads every response through
`TushareDependencyStore`, requires each row to match its `ts_code` query, and
uses only consolidated cumulative statements for ordinary industrial companies
(`report_type=1`, `comp_type=1`). A decision session may use a statement only
when both its announced date and actual announced date, if present, are strictly
before that session. For each security it selects the latest report period
common to all three visible statements, then the latest visible revision of
each. Same-day conflicting revisions are rejected. Financial firms produce
null features with `unsupported_company_type` rather than being silently
calculated using the industrial formula.

The formulas are operating cash flow divided by positive attributable profit,
same-quarter cumulative revenue divided by the visible prior-year quarter's
revenue minus one, and liabilities divided by positive assets. Missing or
invalid denominators produce nulls; malformed nonnumeric values or conflicting
rows are rejected. Each row records its report period, latest source announcement
day and source status. A stable digest of all panel rows binds those values to
the manifest alongside the Parquet checksum. The manifest pins all raw snapshot
generations, checksums, fetch times, calendar partitions, formulas, code and
lockfile; its single Parquet
panel is read back before immutable publication and checked again on read.

```sh
.venv/bin/python scripts/build_tushare_financial_candidates.py \
  --source-root <raw-source-root> --bars-root <canonical-bars-root> \
  --candidate-root <diagnostic-store> \
  --snapshot-generations-json <income-cashflow-balancesheet-id-map.json> \
  --start-date <YYYY-MM-DD> --end-date <YYYY-MM-DD>
```

The ID map has `income`, `cashflow` and `balancesheet` keys, each containing a
nonempty list of raw generation IDs. Tushare's 2000-point statement APIs are
queried by security; [income](https://tushare.pro/document/2?doc_id=33),
[cashflow](https://tushare.pro/document/2?doc_id=44) and
[balancesheet](https://tushare.pro/document/2?doc_id=36) document the fields
and report/company types. Historical backfills cannot establish provider
transaction-time vintages or complete endpoint coverage. The manifest fixes
`strict_pit_eligible`, `historical_vintage_verified` and
`source_coverage_verified` to false. The financial screening CLI reads that
generation with raw and calendar lineage, reads labels through `LabelStore`,
and optionally binds a reviewed v3 config for the bounded turnover cost proxy.
It rechecks the panel digest and announcement timing, then writes a diagnostic
report exclusively. The report includes per-factor IC/RankIC and HAC summaries,
daily coverage, pairwise collinearity and top-N turnover. The three eligibility
and coverage flags remain false; unavailable factor values remain null.

```sh
.venv/bin/python scripts/screen_tushare_financial_candidates.py \
  --candidate-root <diagnostic-store> --candidate-generation <generation-id> \
  --source-root <raw-source-root> --bars-root <canonical-bars-root> \
  --label-root <label-store> --label-generation <label-generation-id> \
  --out <new-report.json>
```

`tests/test_tushare_financial_screening.py` covers report schema and lineage
bindings, unavailable values, changed factor rows, invalid announcement dates,
calendar drift, missing cost binding and CLI refusal to overwrite a report.
These are synthetic checks. No real financial candidate generation has been
screened against historical labels, accepted into a factor set or used in a
trading comparison.

`tests/test_factor_screening.py` covers direct/inverse IC, collinearity,
membership turnover, reviewed-config cost calculation, missing-calendar
transitions, invalid inputs, and a published-generation integration with report
schema/provenance validation.
On the worktree at HEAD `2d713260eef73d595bf75bb1bd06899a8929dad1`, the full
suite passed with `.venv/bin/python -m pytest` (`1474 passed, 33 skipped`) and
`.venv-qlib/bin/python -m pytest` (`1506 passed, 1 skipped`).

`tests/test_evaluation_metrics.py` covers hand-calculated excess/IR/win rates,
initial-capital drawdowns and recovery, yearly/regime grouping, HAC overlap and
missing-day spacing, IC ties/coverage and invalid inputs.
`tests/test_evaluation_report.py` exercises real reviewed backtest stores and CLI,
published prediction/label/dataset-manifest inputs, mismatch refusal, altered
reviews/configs/artifacts, forged-but-rehashed metrics, interrupted publication,
idempotence and root-alias/internal-symlink boundaries. An isolated in-memory
mutation disables comparability and overlap-lag guards; all five corresponding
regressions then fail.

`tests/test_evaluation_benchmark.py` covers changing daily membership, all three
weighting rules, normalization, complete-policy refusal of missing/invalid
point-in-time exposures, listwise renormalization/disclosure, `UNKNOWN`
separation, combined control-plus-tradeability accounting, v2/v3
publication/readback/tamper rejection and v1 compatibility. It also checks that
tradeability uses the next governed execution session and that suspension takes
precedence over missing facts for the same key.
`tests/test_market_regime.py` checks adjusted-close return construction,
prior-session-only classification, all-three-state publication, immutable
readback and tamper rejection. `tests/test_evaluation_report.py` checks that a
regime provenance checksum is bound and mismatches fail closed.
`tests/test_factor_neutralization.py` covers row-aligned same-session
OLS residualization, null preservation, zero liquidity, unsupported controls,
rank deficiency, malformed exposures, PIT exposure store publication/readback,
preprocessing-v2 dataset replay and tamper rejection. The active quality registry
registers both passed-only review families, and the active trust anchor pins the
registry digest. Reviewed publication is enabled when approved source data and
quality decisions are supplied; no real PIT panel is available.
`tests/test_publish_feature_preprocessing.py` additionally verifies that an
explicit `--drop-missing-exposure-rows` request removes only keys absent from the
reviewed exposure panel and records source, matched and missing row/instrument
counts in the candidate report. Without that flag, exact-key misses still refuse.
A real 2022-12-22 full-market Alpha158 diagnostic then reduced 4,901 source rows
to 4,873 matched rows and disclosed 28 fully dropped instruments; the 4,873-row
frame had no null cells or duplicate keys. Its 26.69-second/1.48-GiB process
observation is diagnostic, and the panel remains ineligible for strict PIT.

The full-sample gap audit separates three meanings rather than treating all nulls
alike: 8,320 rows/34 instruments lack a SW2021 effective interval; 72 rows/72
instruments correspond to an explicit prior-session `suspend_d(S)` and therefore
no `daily_basic` row; seven rows have null `turnover_rate_f` while
`turnover_rate`, `float_share` and `free_share` remain finite. Main model results
use explicit listwise exclusion and retain a per-key reason. Qlib documents
suspended OHLCV/factor values as NaN and exposes drop/fill processors as explicit
research choices, while Alphalens drops incomplete factor/group rows and rejects
missing industry mappings; this supports semantic handling rather than automatic
zero filling. GICS methodology treats sector classification as coverage expected
for equity securities. A future sensitivity run may encode an explicit UNKNOWN
group, but it must not replace the complete-coverage result. The v3 full-market
panel derives all ten null free-turnover values it can prove as
`turnover_rate * float_share / free_share` only after finite, nonnegative and
share-order validation (`0 < free_share <= float_share <= total_share`) and
records every source key. Seven derived observations enter the sample; the
remaining 8,392 excluded sample rows are the 8,320 industry gaps plus 72 explicit
suspensions, not additional liquidity failures. See
[Qlib data](https://qlib.readthedocs.io/en/latest/component/data.html),
[Alphalens](https://github.com/quantopian/alphalens/blob/master/alphalens/utils.py),
[GICS](https://www.msci.com/documents/1296102/11185224/GICS+Methodology+2023.pdf)
and [Tushare daily_basic](https://tushare.pro/document/2?doc_id=32).

The 2026-10-31 worktree ran the four
related suites (`test_evaluation_benchmark`, `test_factor_neutralization`,
`test_factor_screening`, `test_experiment_archive`) with `43 passed`; the
continuous replay related suites had `69 passed, 1 skipped`. After adding the
PIT membership reader, its benchmark/index-membership suites passed `37` tests,
and the benchmark-stage full suites passed with `.venv/bin/python -m pytest`
(`1541 passed, 33 skipped`) and `.venv-qlib/bin/python -m pytest`
(`1573 passed, 1 skipped`) at HEAD `cd1befb4b5fcbe954e16aea148cc2332dbc1dc21`. Following
trust-anchor activation and review fixes, final sequential suites on the same HEAD
passed with `1563 passed, 33 skipped` and `1595 passed, 1 skipped`, respectively.
The final 2026-11-30 worktree based on commit `40dac73` passed
`.venv/bin/python -m pytest --tb=short` (`2147 passed, 44 skipped, 389 warnings`).
The Qlib suite's code/behavior portion passed `2189` tests with one skip before
the expected source-pin refresh; after re-pinning, the source-pin targeted test
passed. Implementation commit `9827c8b` then passed exact-SHA CI run
`46307492821`: all 10 dev+real and Qlib cells plus the F4 aggregate succeeded;
every gate artifact recorded that commit and `test_result=passed`, with common
dev+real lockfile `6bc96735…` and Qlib lockfile `e187bb96…`. Earlier exact-SHA
CI run `46293724726` remains historical evidence for `e3932c4`.
The 2026-11-07 uncommitted worktree based on HEAD `9f6397a74005965726b7d9b88d085f1efaeae21f`
ran the continuous/benchmark targeted suites with `39 passed` and
`.venv/bin/python -m pytest` with `1703 passed, 38 skipped`. The v4 receipt,
cross-fold receivables, pending terminal claims, source-version binding,
schedule readback and benchmark ledger retry use synthetic reviewed inputs;
no real annual v4 replay or Qlib full suite was run in this change.

The 2026-11-11 multi-fold change on the uncommitted worktree based on HEAD
`9f6397a74005965726b7d9b88d085f1efaeae21f` published and read back a
local two-fold diagnostic from the already passed linear/LightGBM attempts and
two immutable per-fold reports. Its generation is
`c8634968444759190e26ac5f79f8a6ad9153278941529ec78b02883db7f70d16`;
the 264-session reset/reinvestment calculation is -13.1926% versus -19.7104%.
The input remains test-key, historically PIT-unverified evidence. This run
did not execute a continuous account or obtain independent quality approval.

The benchmark path publishes complete and listwise v1/v2/v3 panels and reuses
the reviewed same-config v3/v4/v5 backtest runner. Equal-weight, market-cap and
industry-neutral annual v3 diagnostics now use one tradeability disclosure.
These paths still do not supply formal one-year OOS evidence, a historical
delisting/universe audit, calibrated capacity, strict PIT history or real
execution evidence. The trading-grade objective remains open until those
external conditions and the unobserved confirmation stage are verified.

## Walk-forward Protocol and Execution

`WalkForwardSpec` declares train/validation/test session counts, rolling or
expanding training, label horizon, purge, embargo, warmup and whether a partial
last test fold is explicitly allowed. The planner reads a published whole-window
calendar through `BacktestMarketDatasetStore`, verifies checksum, manifest digest
and content generation, and preserves its store locator and full session list.
It does not infer trading dates from weekdays or surviving feature rows.

Warmup is at least 60 sessions before each training start. Purge must be at least
the label horizon, with embargo added between train/validation and
validation/test. Test folds are disjoint and contiguous in the supplied calendar.
The planner reserves horizon sessions after each test end for observing labels;
the request window must run from train start through this observation tail.
Unassigned short tail sessions are named, or become an explicitly partial fold.
Each plan is regenerated from its spec/calendar on read, so rehashing an edited
fold, qualification flag or overlap does not make it valid.

The execution coverage screen requires both 240 OOS sessions and 365 inclusive
calendar days. It is a conservative protocol screen, not proof of complete
historical data or all market states. Short diagnostic execution requires
`--allow-short-diagnostic`; the plan and attempt retain failed one-year coverage
and never certify the trading strategy. Calendar budgeting alone also does not
prove that raw bars/factors actually contain a sufficient warmup history.
Plans include the absolute published-calendar store root in their identity;
moving the store or changing its path spelling requires a newly published plan.

Planning example (the spec JSON can contain
`{"train_sessions":252,"validation_sessions":63,"test_sessions":21}`):

```sh
.venv/bin/python scripts/run_walk_forward.py --mode plan \
  --calendar-root <market-store> --calendar-generation <id> \
  --calendar-checksum <sha256> --spec-json <spec.json> --output-root <evidence-store>
```

Execution uses `--mode execute --project-root . --plan-generation <id>
--jobs-json <jobs.json> --output-root <evidence-store>`. Jobs, in fold order, name
`request_json`, `data_root`, `quality_decisions_json`, and optionally
`decision_provider_json`, `membership_root`, `market_dataset_root`,
`paper_risk_documents_json`. Paths use the command's current working directory.
Unknown job fields, including external scores, are rejected. All requests and
their upstream data must be prepared/published/reviewed through existing owning
interfaces; the batch runner neither mutates a published request nor invents
data bindings or reviews. This command does not automatically publish the
fold-specific factor/label/preprocessing inputs or synthesize reviewed requests.

Before the first fold, the batch validates every request identity/stage plan,
exact split/window, fixed model/portfolio/missing-data/environment settings,
actual source/lock bindings, label horizon/digest, reviewed backtest config,
per-fold calendar and shared cost/execution/capital settings. Reviewer-document
shape and required paired roots/paper-risk document structure are checked too.
For v9–v11 the backtest config and its governed calendar cover the test split
plus its following execution session; older requests retain their whole-fold
config window.
For every v5–v11 fold the batch also resolves the paper market, action/calendar
and suspension bindings before the first fold publishes. V9–v11 additionally
read the newer execution-facts template and require its full
paper session sequence to equal the protocol test dates followed by exactly
one execution session; v11 additionally reads each fold's issuer tax review.
V10/v11 additionally check each fold's signed LightGBM selection credential and
its split/model template before the first fold. A missing later-fold input,
including a v11 tax review, a v7/v8 market binding, or an intermediate test date
therefore fails the preflight before any immutable fold result is written.
Full factor/preprocessing resolution remains with each owning research run.
`ResearchFoldExecutor` invokes the accepted `_execute` entry without external
scores, so inference comes from that fold's trained artifact.
For v3/v4 configs the preflight also reads every bound raw canonical partition
and the execution-facts table and checks their complete fold calendar before
any fitting starts. V4 additionally reads and normalizes the reviewed
corporate-action panel against that calendar, including its complete rights
and dividend coverage attestations. For a v11 request, preflight reads the
issuer review and requires a v5 backtest config with the same paper window,
market, action and tax bindings; the v5 config branch reads the governed paper
bar set and execution facts. Risk constraints must remain fixed across folds.
The shared request-plan check is a static validator, so batch preflight does
not initialize or exercise the rest of the single-runner object.
The current adapter calls the runner's static `_validate_plan` with a
request-only `SimpleNamespace`; this is valid while that helper reads only
`plan.request`. If the validator begins depending on runner state, it must be
extracted as a pure request validator rather than silently making preflight
construct a runner.

After a fold, verification re-reads request/result identities, the complete
dataset payload, declared splits and label binding, all test-date predictions,
trained run/artifact/dataset/prediction lineage, model review and the reviewed
backtest/config. Every planned test session must appear exactly once in both
prediction and target-weight bindings. Actual ordered features, factor version
and label semantics must stay fixed across folds. A failure stops later folds
and records the verified prefix plus failing fold/request/run/data-root context.

Each fold retains independent initial capital and its existing backtest result.
After all folds pass, `run_walk_forward_continuous_backtest.py` can re-read their
research results, reviewed v3/v4/v5 backtests and target-weight partitions, then send
the ordered OOS targets through one `BacktestEngine` v3/v4/v5 run. Cash and holdings
carry across fold boundaries; independent fold PnL is not concatenated.

Continuous replay requires a separately published and reviewed v3/v4/v5 config in
the backtest root. Its calendar, raw prices, execution facts, suspension data
and corporate-action data must cover the contiguous OOS decision sessions plus
two following sessions: the first executes the last OOS target, and the second
is the terminal liquidation attempt. Cost, execution, initial-capital and risk
settings must match every fold config; v4 accepts v3 or v4 fold sources, and v5
accepts v3/v4/v5 fold sources, when their shared economics agree. V4/v5 source
folds must have the same dividend accounting policy; v5 folds must also have the
same tax-account model. The replay result gets its own
external quality decision; the orchestration layer never creates one. The
immutable receipt binds the plan, passed attempt, result, composite target
sequence and each source target-weight store. Receipt reads re-verify fold
research/backtest lineage and target sources through their owning stores. For
rebalance intervals above one session, the sequence identity includes the
decision dates scheduled from each fold's own first OOS target. Receipt reads
recompute those dates using the verified replay config and fold targets before
accepting the sequence identity; an identical retry can then reuse the result.

V4 replay reads its reviewed `corporate_action_events` panel for the complete
window and lets the engine carry dividend cash and stock receivables across fold
boundaries. It uses receipt version 3, whose sequence identity binds the v4
event panel, accounting model and source fold versions. The receipt rechecks
the actual daily execution schedule against each fold's rebalance phase, plus
terminal holdings, cash receivable and stock receivable values against the v4
result; `terminal_liquidation` is true only when all three are zero. The CLI
returns the two outstanding claim values on publication and reuse. V3 receipt
version 2 and legacy version 1 keep their original semantics. V4 requires a
complete reviewed dividend and rights-exclusion panel; the latter's whole-window
exclusion may have a PIT limitation. Synthetic tests cover the accounting path;
no real annual continuous replay has been claimed.

V5 replay additionally requires `--tax-review-json` whose bytes and issuer
documents match the reviewed v5 config and event panel. One domestic-individual
tax book carries acquisition lots, taxable dividend entitlements and unpaid tax
across every fold. Receipt version 4 binds the tax review and model in its
target-sequence identity and records total dividend tax, terminal payable and a
hash of the terminal tax-book snapshot. Readback revalidates the issuer files
and recomputes those values from the published result. A forced sale in the final
session can leave sale-day tax payable: NAV has reserved it, but the simulated
cash debit occurs on the next governed session. In that case
`terminal_liquidation` is false even if holdings and receivables are zero. This
receipt proves the synthetic replay contract only; reviewed annual issuer inputs
and the matching paper tax account remain outstanding.

The final session forces a zero target at its open while retaining T+1
sellability, price-band, suspension, participation, risk and cost guards. The
receipt records the attempt, terminal holdings value and any unfilled statuses;
for v3, `terminal_liquidation` is true only when close-marked holdings reach zero.
Incomplete liquidation is reported as such, and trading acceptance remains
uncertified. This path does not prove one-year data completeness, coverage of
three market states, PIT universe completeness, calibrated costs or strategy
profitability.

```sh
.venv/bin/python scripts/run_walk_forward_continuous_backtest.py \
  --walk-forward-root <evidence-store> --attempt-json <passed-attempt.json> \
  --backtest-root <v3-v4-or-v5-market-store> --backtest-config-generation <reviewed-config-id> \
  --quality-decision-json <external-result-review.json>
```

For v5 add `--tax-review-json <reviewed-issuer-tax-input.json>`.

The command refuses a failed or incomplete attempt, mismatched source lineage,
missing target date, economics drift or incomplete replay window. An identical
retry reads and verifies the existing receipt, result and target-weight sources
without re-entering the backtest engine. A new attempt or config identity creates
a different target-sequence identity.

Completed-result retry is explicit: the adapter discovers one immutable result
for the original request/run and reads it before entering any publisher, then
performs all owning-layer verification again. A malformed or ambiguous completed
result fails closed; it never falls back to re-fitting. Incomplete runs retain
the existing stage-ledger resume behavior. No artifact or ledger is removed,
rewritten or marked failed to force a repeat.

Storage is versioned JSON evidence under
`walk_forward/plans/plan=<id>.json` and
`walk_forward/attempts/plan=<id>/attempt=<uuid>.json`. Publication uses staging,
fsync and atomic hard-link creation; plans are idempotent only byte-identically,
and each attempt has a new path. Reads recheck checksums, recompute plans and
verify attempt scope, coverage and ordered fold records. Attempt metadata alone
is not an independent replay of trained models; owning outputs remain the
verification authority. Root aliases are supported; links inside evidence paths
are rejected. These records are not model-quality contracts.

`tests/test_walk_forward.py` and `tests/test_walk_forward_runner.py` cover the
calendar/split rules, short coverage, partial tails, tampering and root aliases,
preflight with real published calendar/label/config stores, cost drift, first
failure stopping later jobs, feature drift, immutable completed-result retry,
and forged attempt metadata. Control-flow doubles are labelled as such. A
Qlib-gated integration test actually fits a purged training split, infers its
OOS date, publishes a backtest and verifies the full owning read path and retry.
It is a short synthetic single-fold integration, not a one-year or multi-fold
real-data experiment. Isolated in-memory mutations of purge, coverage and retry
guards make their respective regression tests fail.

The 2026-11-29 shared-kernel worktree additionally passed targeted v4
owning-store, request-v12, walk-forward preflight and v5 reconciliation tests.
Full local suites passed `2135 passed, 44 skipped, 389 warnings` and
`2178 passed, 1 skipped, 454 warnings`; commit `a70f3bf…` passed exact-SHA CI
`46277651739` across all 10 dev+real cells, four Qlib cells and F4. The
244-decision paper result remains a
test-key deterministic diagnostic, not a one-year independent quality result.

## Unknowns and Pending Confirmation

- A one-year historical multi-fold run from newly published fold inputs has not
  been executed; historical onboarding and PIT-universe evidence remain pending.
- Terminal liquidation is attempted under the v3 guards and verified in the
  receipt, but suspended/limited/participation-blocked shares can remain. Costs
  are the same configured model assumptions and are not calibrated. The benchmark
  CLI can now consume the continuous walk-forward backtest result and receipt to
  reuse its fold-wide rebalance schedule and terminal liquidation. A real
  multi-fold strategy/benchmark comparison still needs historical PIT data.
- The legacy `backtest_result.v1` schema rejects `sharpe_ratio: null`, even when
  the engine legitimately produces no holdings/return variance. This is captured
  by `test_legacy_v1_cash_only_fold_exposes_undefined_sharpe_contract_gap`.
  New v3 results accept undefined Sharpe as null; original v1/v2 folds retain
  their published schemas and still fail closed in that case.
- The label-leg audit compares every requested raw partition date with the
  separately governed calendar and refuses a missing middle session. It does
  not certify the historical PIT completeness of the delisting source.

## Cost and Capital Stress

`scripts/run_backtest_stress.py` requires one published v3 baseline, an explicit
capital grid and capacity thresholds, and external quality decisions for both
configs and results. Its first action after readback is to replay the baseline
from the actual raw-price/facts/market stores and signed target weights. Every
artifact value and summary must match; a baseline produced with an unavailable
extra risk gate or different implementation is refused before variant publishing.

```sh
.venv/bin/python scripts/run_backtest_stress.py \
  --data-root <store> --baseline-generation <v3-result-id> \
  --capital-grid 10000 100000 1000000 \
  --minimum-fill-ratio 0.95 --maximum-risk-breach-sessions 0 \
  --require-positive-return --quality-decisions-json <external-provider.json> \
  --report-root <diagnostic-store>
```

The required thresholds in this example are experiment choices, not calibrated
recommendations. Three cost cases run at baseline capital: commission rate and
minimum fee ×2 together; slippage ×2; fill-rate multiplier ×0.5. Each grid point
uses base economics with changed capital. Inputs and target-weight generations
stay fixed. Each changed config gets its own reviewed identity, and each replay
is published through `BacktestResultStore`; no old signed config is edited or
reused as approval of new economics. Existing reviewed outputs are recovered
and verified on retry; ambiguous config reviews fail closed. The command does
not create quality signatures. Code/lock/HEAD observations are bound to the
report, and a change detected during the batch refuses report publication.

`BacktestStressStore` publishes immutable, atomically written diagnostics under
`backtest_stress/generation=<id>/manifest.json`. Reads verify all referenced
reviewed results/configs, recheck raw/fact/target input bytes, enforce the exact
declared variants and target lineage, recompute metrics from equity/daily/fill
artifacts, and recompute every conclusion. Rehashing edited capacity conclusions
cannot make them pass. Metrics reconcile returns with initial capital and NAV
and include actual fees, slippage/impact, fill ratio, unpriced orders and risk
breach sessions. An unpriced order or undefined fill ratio cannot qualify a
capital point, even when the minimum-fill threshold is zero.

`maximum_tested_capital_meeting_policy` is the maximum qualified **tested grid
point**, with no monotonic interpolation or claim about larger capital. Policy
can require positive net return. `positive_base_and_stress_returns` only checks
the signs of the four costed replay returns; it does not certify stable excess
return, statistical significance or market-state coverage. Lower assumed fills
can improve a losing strategy's return; the report does not impose a preferred
outcome. `diagnostic_only: true`, `assumptions_not_market_calibrated` and
`market_capacity_certified: false` remain explicit. Real liquidity/impact
calibration, historical source approval and trading acceptance remain pending.
