# Portfolio, Backtest, Risk Control Plane, and Paper Execution

> Current behavior reference. Last checked: `2026-11-30` for shared-kernel paper v4, strict v5 reconciliation, the complete retrospective corporate-action panel and TDX minute-liquidity capacity calibration against implementation commit `0e8f625`. Its exact-SHA CI/F4 run `46320689889` passed all 11 jobs and all 10 downloaded artifacts matched the commit, result and expected lockfile. Earlier observations retain their original pins; live-source, independent approval and release certification remain separate.

## Responsibilities and Boundaries

Four adjacent layers are documented together because they are verified as one chain and are only reachable as a chain. They are still distinct responsibilities:

| Layer | Responsibility | Explicitly not |
| --- | --- | --- |
| Portfolio (`src/uq/portfolio/builder.py:33`) | turn published predictions into governed target weights | order generation, execution |
| Backtest (`src/uq/backtest/engine.py:50`) | deterministic daily T+1 simulation with costs and guards | order submission, live data |
| Risk Control Plane (`src/uq/risk/*`) | cross-cutting policy/event/decision/exception governance at publication and order gates | an independent business layer |
| Paper Execution (`src/uq/execution/*`) | versioned deterministic paper fills, costs and continuous next state; v4 uses the same execution arithmetic as the backtest | broker connectivity, live market data or evidence of realized fills |

The Risk Control Plane is deliberately **not** a pipeline stage: it has no independent revenue objective and must be bound to a policy, a review, an action under review, and context (`docs/layer-architecture.md` §4).

## Authoritative Sources

| Fact | Authoritative path |
| --- | --- |
| Weight construction and constraints | `src/uq/portfolio/builder.py:33` `PortfolioBuilder.build` |
| Backtest execution, guards, cost model | `src/uq/backtest/engine.py:50` `BacktestEngine.run` |
| Domestic individual dividend tax accounting component | `src/uq/backtest/dividend_tax.py` `DomesticIndividualDividendTaxBook` |
| Paper domestic individual dividend-tax session book | `src/uq/execution/paper_tax_book.py` `PaperDomesticIndividualTaxBook` |
| Versioned issuer tax-input review reader | `src/uq/backtest/dividend_tax_review.py` `load_domestic_individual_tax_review`, `config/schemas/contracts/corporate_action_tax_review.v1.json` |
| Retrospective tax-input source audit | `src/uq/backtest/dividend_tax_input_audit.py` `audit_dividend_tax_inputs`; its report is diagnostic and is not an issuer decision |
| Risk decision engine and rule taxonomy | `src/uq/risk/engine.py`, `src/uq/risk/engine.py:41` `_SUPPORTED_METRICS`, `src/uq/risk/engine.py:57` `_ORDER_RULE_SCOPES` |
| Risk manifest/canonical identity | `src/uq/risk/contracts.py:106` `risk_contract_identities`, `:83` `validate_risk_contract` |
| Immutable risk stores | `src/uq/risk/stores.py:73`–`:204` |
| Publication gate | `src/uq/risk/adapter.py:61` `PortfolioPublicationRiskGate.gate` |
| Single-use publication authorization | `src/uq/risk/publication.py:9` `ConfigPublicationBinding` |
| Paper order planning | `src/uq/execution/planner.py:13` `PaperOrderPlanner.plan` |
| Paper matching | `src/uq/execution/engine.py:18` `PaperExecutionEngine.execute` |
| Paper portfolio state evolution | `src/uq/execution/state.py:20` `PaperPortfolioStateBuilder.build` |
| Shared execution arithmetic | `src/uq/execution/kernel.py` `ExecutionModel`, `quote_execution`, `execute_requests` |
| V4 paper plan, settlement and session construction | `src/uq/execution/v4_session.py` `build_v4_order_plan`, `build_v4_paper_session` |
| Shared-kernel paper v4 planner/executor | `src/uq/execution/v4_kernel.py` `PaperExecutionKernelV4` |
| Governed market/calendar source for paper | `src/uq/execution/market_dataset_publisher.py:29` `MarketDatasetPublisher`, `src/uq/execution/market_source.py:23` `PublishedPaperMarketData` |
| Research-chain stage adapter for paper | `src/uq/execution/stage_adapter.py:61` `PaperExecutionStageAdapter` |
| V4 paper stage adapter using v2 stores | `src/uq/execution/v4_stage_adapter.py` `PaperV4StageAdapter.run` |
| Shared-kernel paper v4 stage adapter | `src/uq/execution/kernel_v4_stage_adapter.py` `PaperExecutionKernelV4StageAdapter.run`; v4 stores in `src/uq/execution/stores.py` |
| Domestic-individual v3 paper owning chain | `src/uq/execution/stores.py` `ExecutionConfigV3Store`, `OrderPlanV3Store`, `ExecutionResultV3Store`, `PaperPortfolioStateV3Store` |
| V5 paper market and continuous v3 stage adapter | `src/uq/execution/market_source.py` `PublishedPaperV5MarketData`, `src/uq/execution/v5_stage_adapter.py` `PaperV5StageAdapter.run` |

## Primary Runtime Paths

**Portfolio.** `portfolio_definition.v1` keeps `top_n_equal_weight`. Version 2 adds `score_weighted`: after the same NaN exclusion, universe filter, descending rank and instrument-ID tie-break, the selected top-N scores are converted to temperature-scaled softmax weights. The calculation subtracts the maximum score before exponentiation, rejects non-finite selected scores and non-positive/non-finite temperatures, applies the single-name cap, then scales down to respect the cash reserve. A cap can leave extra cash because this version does not redistribute clipped weight. Both versions retain the turnover guard: `max_turnover` requires the previous target weights unless `initial_state` is set, and the published manifest records `previous_target_weights_generation_id: null` for the first-state exemption.

Version 3 adds `risk_parity`. It first selects top-N by the existing score policy, then solves long-only equal risk contributions from sample covariance over the configured `lookback_sessions` (recommended starting value: 60 trading sessions, explicitly pinned in the reviewed request). `PortfolioRiskReturnsStore` accepts offline decimal simple returns from adjusted closes and binds them to an immutable, published backtest calendar and a declared source/approval reference. Observations are available only after session close; each decision uses exactly the configured sessions strictly before that date. The selected basket must have a complete finite return panel, and covariance must be symmetric positive definite; missing history or a failed solver rejects weight construction. Single-name, cash and turnover constraints still apply after the ERC solve and can therefore change the final risk contributions. The default Research Chain route is request v8 with the reviewed portfolio template v3; v1/v2 semantics remain unchanged. `scripts/publish_portfolio_risk_returns.py` is the offline publisher. It does not invent returns or fetch external data.

Portfolio v3 also implements `industry_neutral`: after score-based top-N selection, it splits budget equally among the represented industries and equally among selected names within each industry. This is industry-balanced within the selected basket, not benchmark-relative neutrality. The per-date labels come from `ExecutionFactsStore`, which the v3 backtest config binds and whose `visible_at` must be no later than that session's open. The request's `industry_source_binding` must name that exact facts generation and the `industry` column. Missing classifications for any selected name reject publication. `max_industry_weight` scales an over-limit industry's weights proportionally and leaves the difference in cash; it does not redistribute that budget to other industries. v1/v2 industry-cap behavior remains fail-closed.

**Backtest v1/v2.** Per session: mark to market, then, on decision dates, compute target shares from T-close NAV at the next session's open with slippage and board-lot flooring, and execute. Side is classified from the **day-start** position and grouped sell → buy → hold: this is a settlement rule, not a comment — a single alphabetical pass once let an early-lettered buy consume cash a later sell had not yet freed and record `skipped_insufficient_cash` in a fundable run. A weight partition containing a corporate-action instrument is refused outright; such instruments must be removed at universe-filtering time.

**Backtest v4 company actions.** v4 is additive; v1/v2/v3 manifests and their
exclusion semantics remain unchanged. A v4 config binds a complete reviewed
`corporate_action_events` panel for its exact date window. The panel must attest
both dividend-source coverage and a complete rights-issue exclusion scan.
The legacy v1/v2 panel has only those claims. Dataset v3 adds a separate
complete-window special-action scan and event rows with an ex-date, source
announcement date, source-document SHA-256 and review reference. Any rights or
special-action instrument listed in the panel is excluded from the entire
backtest window. Multiple distinct special events may name the same instrument.
Dataset v4 binds a review-v3 document and adds a complete-window same-day
dividend-resolution marker containing that document's byte digest. A reviewed
`sum_distinct` decision adds the listed source records; `deduplicate` keeps one
only when the listed records have identical amounts and settlement dates. Both
decisions require the exact latest source-record IDs, an issuer-document byte
checksum, and a checked expected total. The publisher emits one economic
dividend per instrument and ex-date, so the cash entitlement is rounded once
at account level. A missing, stale or conflicting decision refuses publication;
review v1/v2 and dataset v1/v2/v3 keep their old ambiguity refusal and identity
rules. The review and source checks are retrospective evidence, not historical
vendor-vintage or independent quality authorization.

When an earlier implemented fiscal period for one instrument/ex-date is absent
from the latest announcement partition, the publisher now refuses the whole
panel before publishing any market dataset. Previously it could omit an
earlier distinct cash distribution. Multiple fiscal periods within the latest
partition still use the existing same-day resolution rule. Review v1–v4
cannot resolve that cross-partition case: their source-ID binding covers only
the latest partition. Repeated rows for the same fiscal period still follow
the existing latest-announcement rule. The input interface and stored panel
versions are unchanged; the failure boundary is stricter. The synthetic
regression is `tests/test_publish_backtest_market_data.py::test_cross_announcement_distinct_plans_cannot_silently_drop_cash`.

Review v5 is restricted to the domestic individual ordinary A-share account.
For each earlier fiscal period absent from the latest announcement partition,
`cross_announcement_resolutions` binds the sorted IDs of **all** implemented
records on the instrument/ex-date, the included subset, issuer notice date,
exact issuer document bytes, and the expected one-event cash/stock totals.
`sum_source_components` requires one included row per fiscal period and an
exact source cash sum; `issuer_total` uses the issuer-reviewed cash amount when
the source rows overlap or disagree with the notice. Both require stock totals
to match included source shares, identical record/pay dates, and a common
listing date for issued shares. Missing, stale, duplicate or changed decisions
fail before any market dataset is published. A reviewed key receives one new
event ID bound to all source IDs, selected IDs, notice bytes and review bytes.
Such v5 reviews publish event-panel dataset v7 with a distinct identity profile;
v5 backtest and v3 tax-aware paper accept v6/v7, while v4 backtest and v2 paper
cannot consume v7. Existing v1–v6 panels remain readable under their own
rules. The added interface is review v5 and panel v7; the account state shape
and tax formulas are unchanged. Synthetic tests cover the producer, owning
readback, v5 account and continuous paper replay. Issuer document binding does
not certify the reviewer's economic judgment or a historical 09:00 source view.

Review v4 adds `pure_share_zero_cash_resolutions`: each decision binds one latest
implemented source-record ID, ex-date, issuer implementation date, exact stock
rate, explicit zero cash and a local issuer-document SHA-256. The publisher
checks the document bytes and rejects a missing, stale or unused decision. Only
when both Tushare cash fields are absent and the source reports positive stock
shares does it use that reviewed economic zero. It derives a new event identity
from the source record and review bytes and emits a `pure_share_cash_coverage`
marker. Dataset v5 uses a separate identity profile and requires both that
marker and the prior same-day resolution marker. Review v1–v3 and dataset
v1–v4 retain their previous null-cash refusal. This supports the ordinary
holder-entitlement interpretation of reviewed pure-share issuer notices;
company repurchase accounts, where stated, do not receive that entitlement.
The v4 config and result keep their existing schema because their immutable
panel generation/checksum binding selects the event-panel semantics; old panels
remain readable under their original versions.

Implemented dividends bind source record identity, approval
reference, announcement/implementation visibility, record/ex/pay/list dates,
and after-tax cash plus stock shares. Entitlement uses end-of-session record-date
shares. Cash and stock receivables enter NAV on the ex-date but cannot fund
orders; cash becomes spendable on the first governed session on/after pay date.
Stock is valued on ex-date, transfers to holdings on the first governed session
on/after listing date, and remains unsellable that session under day-start T+1.
Fractional stock entitlements, missing dates, incomplete coverage, or invalid
event bindings fail closed. A v3 panel lacking the special coverage marker, a
legacy panel carrying special rows, an out-of-window special ex-date, a late
announcement or an invalid event identity is rejected. The result publishes a separate company-action
ledger and terminal receivable summary. This models reviewed dividend cash/stock
events; it does not model rights subscriptions, taxes beyond the supplied
after-tax amount, or live corporate-action corrections. The 2023-07-17
`688466.XSHG` bonus-share notice specifically makes tax depend on investor
type and, for domestic individuals and funds, holding period at sale; an
economic-zero cash review alone cannot account for that later liability. See
`src/uq/backtest/corporate_actions.py`, `src/uq/backtest/engine_v3.py` (`run_v4`),
and `tests/test_backtest_v4_corporate_action_engine.py`.

### Domestic individual tax component

The approved simulated-account class is an ordinary domestic individual
holding unrestricted A shares. The standalone
`DomesticIndividualDividendTaxBook` accepts reviewed *gross* cash income and
the actual issued bonus-share count × reviewed face value, attaches that income
to the record-date shares, and computes sale-time tax by FIFO acquisition lots.
Its input for each instrument is one end-of-day **net** share change, so an
intraday sale offset by a buy is not treated as a taxable transfer. Holding
periods use natural months/years: up to one month 20%, over one month through
one year 10%, over one year 0%. For each event and holding-rate bucket,
cash-dividend tax and stock-dividend tax are rounded separately to cents;
the component sums those rounded amounts for the net sale. The
component tracks ex-date activation, stock listing with T+1, and a
version 3 JSON-safe snapshot for restart. The version 3 event state separately
records bonus and capitalization shares: both add to holdings on listing,
while only bonus shares contribute face-value dividend income. Version 1 and
2 snapshots remain readable; version 1 retains its original combined-income
rounding, and newly recorded entitlements use the split calculation. It rejects missing entitlement,
duplicate daily settlement, oversale, early sale and malformed snapshots.
The rates and net-change/FIFO rule follow [财税〔2015〕101号](https://shanghai.chinatax.gov.cn/zcfw/zcfgk/grsds/201509/t418999.html)
and [深圳证监局的中国结算政策问答](https://www.csrc.gov.cn/shenzhen/c105614/c1575308/content.shtml).
[中国结算上海分公司业务指南](https://www.chinaclear.cn/zdjs/dsh/202503/48f86699863d4b47bed4aa200ccae43e/files/%E4%B8%AD%E5%9B%BD%E8%AF%81%E5%88%B8%E7%99%BB%E8%AE%B0%E7%BB%93%E7%AE%97%E6%9C%89%E9%99%90%E8%B4%A3%E4%BB%BB%E5%85%AC%E5%8F%B8%E4%B8%8A%E6%B5%B7%E5%88%86%E5%85%AC%E5%8F%B8%E8%AF%81%E5%88%B8%E5%8F%91%E8%A1%8C%E4%BA%BA%E4%B8%9A%E5%8A%A1%E6%8C%87%E5%8D%97.pdf)
specifies separate cash/stock tax formulas and cent rounding; [Tushare's
dividend fields](https://tushare.pro/document/2?doc_id=103) distinguish
`cash_div_tax` (gross) from `cash_div` (after tax); the new account path
uses an issuer-reviewed gross amount rather than inferring it from a
vendor field alone. [国家税务总局的北交所政策说明](https://www.chinatax.gov.cn/chinatax/c101835/c5176319/content.html)
documents the same holding-period rates for domestic individual BSE holdings;
the [688466 implementation notice](https://static.cninfo.com.cn/finalpage/2023-07-11/1217263906.PDF)
states a 1 CNY face value for each issued bonus share. The v5 backtest binds
this component to the v6/v7 event panel and issuer review; the separate paper
session component uses the same reviewed amounts. The v4 backtest and v2 paper
account retain their after-tax semantics, and positive bonus-share events
remain blocked by the v4 publisher. An account holding no shares on record
date records zero bonus income even when the issuer review specifies a
positive face value. Broker/CSDC allocation below the documented
event/rate rounding level, restricted shares,
other account types and non-trade transfers are outside this component's
declared scope; paper publication still requires a new event/state version
and account reconciliation to bind the reviewed facts.

The standalone tax book computes a sale-date liability but does not debit
account cash. [ChinaClear Shanghai's settlement guide, §3.10.1](https://www.chinaclear.cn/zdjs/qsh/202503/4eca829ef75347e497cd104359030e6e/files/%E4%B8%AD%E5%9B%BD%E8%AF%81%E5%88%B8%E7%99%BB%E8%AE%B0%E7%BB%93%E7%AE%97%E6%9C%89%E9%99%90%E8%B4%A3%E4%BB%BB%E5%85%AC%E5%8F%B8%E4%B8%8A%E6%B5%B7%E5%88%86%E5%85%AC%E5%8F%B8%E7%BB%93%E7%AE%97%E8%B4%A6%E6%88%B7%E7%AE%A1%E7%90%86%E5%8F%8A%E8%B5%84%E9%87%91%E7%BB%93%E7%AE%97%E4%B8%9A%E5%8A%A1%E6%8C%87%E5%8D%97.pdf)
says the clearing company computes sale-day liability and sends details to
participants before 05:00 on the next trading day; participants then collect
from investor cash accounts. Backtest v5 carries a sale-day payable and a
separate next-session debit, with NAV and spendable cash reconciled at each
step. The exact debit session is a declared simulation assumption.

`audit_dividend_tax_inputs` reads each selected announcement partition through
`DividendEventStore`, retains its generation, byte checksum and fetch time,
and classifies the latest implemented record for each instrument/ex-date.
A version 3 diagnostic report instead lists every owning-read source record
when an earlier fiscal period is absent from the latest partition, without selecting or summing
their cash and stock values. This makes such keys explicit in the audit;
report v1/v2 files remain historical evidence.
A tie on the latest announcement date remains ambiguous. Missing cash values
are tested with pandas null semantics; a null stock component is classified
separately when the present component explains the reported total. Positive
bonus components always need issuer face-value review, even when the other
stock component is absent. The
report explicitly leaves empty-response coverage and issuer approval unknown.
`scripts/audit_dividend_tax_inputs.py` writes a new report only; it does not
publish an event panel or change an account. Its regression is
`tests/test_dividend_tax_input_audit.py`.

`load_domestic_individual_tax_review` adds a version 1 diagnostic review input
for the domestic individual ordinary A-share account class. The review names
one immutable event-panel generation and checksum and one issuer document per
dividend event; the reader checks the panel through its owning store, every
document byte, event IDs and dates, gross cash at least the panel's after-tax
cash, bonus shares no greater than the panel's stock total, positive face
value for positive bonus shares, and notice publication no later than the
record date. It refuses missing, extra or duplicate event decisions and unsafe
document paths. A string approval reference and matching file checksum do not
prove independent issuer interpretation or a historical market-time version.
This reader returns verified input amounts and a review-byte digest; no current
paper account consumes those amounts. The v5 backtest account consumes them
through `BacktestEngine.run(..., tax_review_path=...)`; its synthetic boundary
tests are `tests/test_dividend_tax_review.py` and
`tests/test_backtest_v5_domestic_individual_tax.py`.

Backtest config/result v5 bind the exact issuer tax review bytes and event-panel
generation. The engine books reviewed gross cash on ex-date, records bonus-share
face value only for reviewed bonus shares, and keeps capitalization shares
untaxed in the tax book. A sell accrues the book's FIFO dividend tax at that
session's close; NAV and same-session buying capacity reserve the payable.
The next governed session debits cash before orders. This debit timing is a
conservative simulation rule: ChinaClear sends sale-day detail to participants
before the next trading day's 05:00, but participant collection time may vary.
The result stores a separate tax ledger, terminal tax-book snapshot and terminal
payable. A final-session sale can therefore leave a payable, already deducted
from NAV, without a subsequent cash debit. Existing v4 results retain their
after-tax cash semantics. The v4 offline company-action publisher still blocks
positive bonus-share events, and v2 paper state has no tax lots; real annual
v5 execution and cross-account reconciliation remain gated on complete reviewed
inputs and versioned paper support.

The shared-capital walk-forward adapter can now execute and verify one v5
account across folds using the same issuer tax review. Its version 4 receipt
binds the reviewed tax input and terminal tax-book hash; an unpaid final-session
sale tax keeps terminal liquidation incomplete. This path has synthetic
regression coverage. The v5 benchmark now reuses the strategy's tax review and
reports terminal tax payable in its liquidation check; paper reconciliation
still requires v5 support before an annual tax-aware comparison is possible.
The evaluation read path now reconstructs v5 holdings and receivables from
published fills and checks spendable cash after tax. Its version 2 NAV
attribution report binds the tax review and separates sale-day tax expense
from next-session cash collection, preserving the result's NAV identity.

`scripts/publish_backtest_market_data.py --contract-version 5` requires a
complete-window company-action review v4 or v5. Review v5 publishes dataset v7
when cross-announcement decisions exist; it keeps reviewed exclusion, same-day
resolution, pure-share zero-cash and issuer-total markers while accepting a
source-backed positive bonus-share component. The panel carries after-tax cash
and total issued-share ratio; the v5 account must separately bind a tax review
for **every** dividend before it can run. A v4 account refuses v6/v7 panels by
generation identity, preserving its existing tax-omission boundary. A
retrospective annual example is published: 3,417 rows including 3,394
dividends, 5 rights exclusions and 21 special exclusions across 13 instruments,
with 59 pure-share and 4 cross-announcement decisions. Rebuilding it from the
source event store, reviewed documents and CSI-All window union reproduces
generation `cc05db37…`. The publisher's source and review checks do not prove
historical vendor vintages or pre-open availability.

The public v4 engine entry point re-reads the config-bound immutable event
panel through `BacktestMarketDatasetStore`, checking its stored byte checksum.
The v4 accounting function independently checks that the supplied in-memory
panel has the same logical generation as the binding before computing NAV.
The offline market-data publisher rejects an implemented dividend with no
`ex_date` before accepting a complete-coverage attestation; it cannot silently
drop that source row. Every canonical bars partition consumed by this publisher
now passes manifest-version dispatch, partition and schema identity, schema-file
checksum, Parquet byte checksum, and schema/row validation. Manifest v2 also
requires its bound passed quality report; directory, manifest, data and v2 report
paths reject symlinks. Failure occurs before any window dataset is published.
This verifies stored bytes and local review bindings, not historical vendor
availability or independent approval of a test-key report. Before publishing
any v4 window dataset, the publisher also scans
canonical `adj_factor` across each security's consecutive available bars and
requires a verified implemented source ex-date in that interval or an explicit
rights/special exclusion whenever the factor changes. A source event whose record date
precedes the backtest window can explain a later factor change without creating
a new entitlement for the backtest account. This catches a dividend absent from the
disclosure store even if a review document says coverage is complete, and fails
before partial calendar/suspension publication. The first observed bar in a
window has no prior factor in this check; a complete independent source review
remains necessary. When a source explicitly reports zero stock distribution,
the publisher allows blank bonus/capitalization component fields. For a
positive stock total, the reported components must be nonnegative and sum to
that total; an unknown component could conceal taxable bonus shares. Cash
remains mandatory unless review v4 explicitly
resolves both blank cash fields for a positive-share event; partial cash data
and unmatched decisions fail closed. In the v4 publication route, a positive
bonus-share component is rejected even if cash is explicitly zero or review v4
proposes a zero-cash decision: the v4 account has no investor-specific tax
policy for a liability that may arise on sale. Capitalization shares with
reviewed zero cash retain the existing path. Multiple
different implemented records on the same instrument/ex-date also remain
ambiguous until their economic relationship is established. The v4 engine rejects target weights naming any reviewed
rights/special-exclusion instrument. `scripts/publish_backtest_market_data.py`
accepts `--corporate-action-review-json` for strict review-v2/v3/v4/v5 documents;
each special source path must be relative to the review file, have no symlink
under that directory and match the declared SHA-256 before any dataset is
published. The publisher omits all ordinary dividend rows for a reviewed
special-exclusion instrument. The review marker is an attestation, not
independent proof that every special event or historical vendor version was found.

**Backtest v3 risk controls.** The reviewed config may set `risk_constraints.max_drawdown_stop` and/or `risk_constraints.volatility_target`. Drawdown is measured from the highest close-marked NAV since the run began; crossing the configured threshold latches a stop, replaces desired weights with cash, and retries liquidation on each later session. Volatility targeting estimates sample standard deviation from completed daily portfolio returns over the configured lookback, annualizes by `sqrt(252)`, and scales target weights by `min(1, target / estimate)` only after the minimum history is available. It never increases exposure. Both controls are visible in daily metrics and summary fields. The stop cannot promise immediate liquidation when price bands, suspensions, participation or turnover prevent a fill. These are reviewed backtest/replay controls and do not replace the separate Risk Control Plane's policy/state/action governance or prove live risk.

**Continuous walk-forward terminal liquidation.** The shared-capital OOS replay calls
`BacktestEngine.run(..., terminal_liquidation=True)` after requiring two sessions after
the final OOS decision: one to execute its target at the next open, and a later one
to attempt selling all remaining day-start shares at the final open. The attempt uses
the reviewed v3/v4 price bands, T+1, suspension, participation, risk and fee rules; it is not
a bypass or guaranteed fill. The `walk_forward_continuous_backtest` receipt version 2
binds the decision/execution dates, remaining close-marked holdings value and any
unfilled statuses, and sets `terminal_liquidation` only when the final holdings value
is zero. Version 3 binds the v4 event panel and its accounting policy, carries
cash/stock receivables across folds, and reports both terminal claim values;
`terminal_liquidation` requires holdings and both claims to be zero. Version 1
receipts remain readable and retain their prior no-liquidation semantics. This
is a post-OOS diagnostic session and is not counted as an OOS decision.

**Valuing a held name across a suspension.** A per-session vendor panel carries only the rows the vendor returned, so a genuinely suspended name can have *no row at all*. The engine keeps a `last_close` map for ordinary suspended-day valuation, distinct from the execution facts' `limit_reference_price` used for the next limit test. On a v4 ex-date with a reviewed dividend event, a suspended holding or stock receivable uses that published limit reference for valuation, even when the price panel has no row; the reference becomes the following suspended sessions' last close. Exposure reconstruction applies the same rule and checks the published NAV. A held name with an unusable close and no valid suspension/reference basis fails closed.

**Risk.** `PortfolioPublicationRiskGate.gate` writes policy, optional state, decision and event evidence **before** deciding, then refuses publication unless the action is executable. Two action sets exist and are deliberately allowlist-shaped: `EXECUTABLE_ACTIONS = {allow, warn}` for portfolio publication and `ORDER_GATE_EXECUTABLE_ACTIONS = {allow, warn, resize}` for orders. A `resize` order is executed only as an allowed-shares constraint. Listing the executable set rather than the blocked set means `de_risk`, `flatten`, `halt_strategy`, `escalate_review`, or any action added to the enum later blocks the order instead of executing unexamined.

**Paper execution.** The v1/v2/v3 paper contracts retain their all-or-none `PaperOrderPlanner` and `PaperExecutionEngine` path with an explicit reject taxonomy (`risk_blocked`, `suspended`, `limit_up`, `limit_down`, `insufficient_cash`, `t1_not_sellable`, `no_market_data`, `lot_size`, …). `PaperPortfolioStateBuilder` then produces the next state, reconciling buys, sellable quantities, average cost and cash. These older contracts and files keep their published semantics.

Execution-config, order-plan, execution-result and paper-portfolio-state v4 add the shared path. `ExecutionModel` owns deterministic quote arithmetic: board lots and minimum buys, sell-before-buy ordering, participation capacity, partial fills, slippage, linear or square-root impact, per-side commission, transfer fee, stamp duty, and lot-aligned cash clipping. `PaperExecutionKernelV4.plan` sizes from the **decision-close NAV before execution-day action settlement** while still using action-settled holdings and facts for order quantities. This distinction matches the vendor backtest: a dividend or listing that becomes available on the execution session changes spendable cash or holdings, but it does not retroactively change the prior close used to size the target. The kernel then executes at the next open, replays the same liquidity and cost arithmetic as v3–v5 backtests, and records requested versus filled quantities, fee components, impact, liquidity cap, reject reason and cash movement per order.

Projected-NAV checks run after participation and cash clipping and can further resize a buy to the largest allowed lot. Rejected or partial orders remain explicit; zero-sized lot residuals are valid plan outcomes and do not count as dropped targets. Requested intent is preserved after cash clipping, so the published result exposes both the target and the actual fill. Four v4 owning stores independently replay their bound market, execution facts, corporate-action and tax inputs before accepting a manifest.

**Capacity calibration.** `scripts/calibrate_execution_liquidity.py` joins a sampled governed daily price row to TDX historical minute bars for the next session and the preceding governed session's volume. It selects trading Shanghai/Shenzhen names across daily-amount quantiles in a training period, repeats in a later validation period, and computes each sample's first 5/15/30-minute volume as a fraction of the decision-day volume used by the backtest. The configured pilot policy chooses the 5th-percentile training fraction and allows at most 5% of that opening-window volume, rounded down to a conservative daily-volume participation cap. The report binds both daily manifests, every selected minute response checksum/server and code/lock identity. It always states `market_capacity_certified=false` and `impact_model_calibrated=false`: minute volume can constrain capacity, while causal price impact requires order-level counterfactual fills or quote/order-book data.

The 2026-11-30 pilot used 60 train samples from six 2023 dates and 60 validation samples from six 2025 dates. Its training 5th percentile was 2.9495%, producing a 0.14% daily-volume cap; 2/60 validation samples exceeded the opening-window rule (3.33% against a 15% limit). Replaying the 252-session linear and LightGBM targets under this cap reduced fill ratios to 97.51%/91.96% and both accounts had three risk-breach sessions. At 10 million CNY, fill ratios were 61.18%/45.84%; at 100 million they were 15.44%/10.82%. No tested capital point met the policy requiring at least 95% fill and zero risk-breach sessions. Those figures are retrospective test-key diagnostics, not a deployment certification.

`execution/corporate_action_book.py` now provides the v4 entitlement transition
component. `from_bound_panels` reads the calendar and company-action panel
through `BacktestMarketDatasetStore`, verifies their generation/checksum, then
normalizes the event schedule. Independent review of the panel remains the
publishing chain's responsibility. Its closed-session snapshot binds the
event panel and can be restored across folds; restoration checks the snapshot
checksum, recorded shares and pending claims against the schedule. Record-date
shares are locked after fills; ex-date cash and share claims remain nonspendable;
cash is released on the first governed pay-date session, while listed shares
are returned as a T+1-locked inventory delta. Sessions must advance in the
governed calendar, and fractional shares fail before state mutation. This
component shares v4 backtest cent rounding and event timing.
When supplied with a v5 issuer tax review, `PaperCorporateActionBook` reads the
v6/v7 event panel and review through owning readers, uses reviewed **gross** cash
per share for ex-date claims and settlement, and emits a distinct version 2
closed snapshot binding the tax review. A v6/v7 panel without its review is
rejected; a v4 book retains its version 1 snapshot and after-tax cash. Snapshot
restoration rechecks the review identity and expected cash claims.

`PaperDomesticIndividualTaxBook` advances beside that tax-aware action book.
On the first governed session it requires empty initial holdings; existing
shares need independently reviewed acquisition lots, which average cost cannot
reconstruct. Each later open checks FIFO lot shares against the previous
holdings, debits the prior session's payable before orders, activates ex-date
entitlements and delivers listed shares. After the caller closes action-book
holdings, the tax book applies each instrument's net share change, accrues
sale-day tax, records reviewed cash/bonus income at record date, and emits a
checksum-bound closed snapshot with review, lots, payable and cumulative tax.
Restoration checks event identity, dates, issued-share components and remaining
lot income against the reviewed issuer terms. The separate tests
`tests/test_paper_corporate_action_book.py` and `tests/test_paper_tax_book.py`
cover gross-cash claims, cross-session sale tax, next-session debit, listing,
insufficient cash and rehashed input rejection. This component is a session
building block used by the four v3 owning stores. The signed v3 state chain
is exercised with a synthetic buy, entitlement, sale-day accrual and
next-session debit. Tax liabilities and fee components round to cents; account
cash keeps the fractional proceeds/notional implied by the execution price,
matching the v5 backtest instead of introducing a daily rounding drift.
The separate `execution_config`, `order_plan`, `execution_result` and
`paper_portfolio_state` v3 schemas now reserve issuer-review binding, gross
cash semantics, tax debit/accrual and a tax-adjusted NAV. Contract validation
checks review/panel identity, a zero-holding initial account, tax snapshot
checksums, payable/cash arithmetic and preservation of v1/v2 reads. The v4
paper template schema declares the same account model. These contracts have
four v3 owning publishers now use separate immutable directories and signed
quality policies. Their read paths re-open the bound event panel, issuer review,
execution facts and market partitions, then replay settlement, fills, tax lots,
payable, cash and NAV against the published predecessor state. A first v3
decision requires zero holdings and starts on the first governed session;
continuation requires the exact preceding v3 state and review binding. Review
byte changes, missing input, stale lineage or a rehashed but inconsistent tax
snapshot reject publication or readback. V1/v2 readers retain their previous
directories and semantics. The direct `PaperV5StageAdapter.run` now requires a
v6/v7 event panel, matching issuer review, empty initial holdings, exact paper
window and signed v3 quality decisions. It advances every governed decision
date, publishes four v3 artifacts per session and supports an identical retry.
It rejects a mismatched review before the first config publication. There is
request v11 selects this v3 stage with an issuer tax review path; v9/v10 still publish v2.
`open_portfolio_session` applies those deltas to spendable cash and day-open
holdings: prior-session buy locks expire, newly listed bonus shares have zero
incremental acquisition cost, and their shares are locked for the listing
session. A surviving holding's average cost is diluted across its new total
shares; shares delivered after the record-date holding was sold start with
zero cost. Invalid opening cash/holdings do not advance the book; a failed
derived settlement restores its closed state. The caller still has to persist
the close-session snapshot after order fills. The v2 state store can persist
and restore that snapshot against the owning event panel. A separate v4 stage
adapter publishes a synthetic continuous v2 chain. Research requests v9/v10 select
that adapter; earlier executable requests retain the v1 adapter.
`tests/test_paper_corporate_action_book.py` covers the transition and source
binding; `tests/test_paper_execution_v2_stores.py` covers signed v2 publication
and readback with synthetic panels. Requests v9/v10 route this v2 chain through
the CLI, and `scripts/reconcile_paper_backtest.py` can compare it with a v4
backtest. These v2 artifacts retain their original all-or-none semantics.

`execution/v4_session.py::build_v4_paper_session` constructs one v2 or v3 result and
next state from a published matching config/plan, target weights, decision/execution
bars, reviewed action book and execution facts. It seeds the first record date
or restores the preceding closed book, settles cash and listed shares before
fills, checks day-open sellable shares, applies fees to average cost, closes the
action book and values both holdings and unpaid stock claims. For v3 it also
debits prior-session tax before orders, accrues sale-day tax into a payable,
reserves that payable from spendable cash and NAV, and carries the closed tax
snapshot and ledger into state. The result draft
is published and read through `ExecutionResultV2Store` before its state manifest
can name that immutable result; `PaperPortfolioStateV2Store` then independently
replays the transition. Synthetic owning-store tests cover ordinary fills and
cash payment plus bonus-share listing on the execution session, and a two-day
continuation that restores the prior published snapshot before payment and
listing. `build_v4_order_plan` settles a separate bound book before planning,
so cash released on pay date and listing-day T+1 locks affect order sizing.
`PaperOrderPlanner.plan` refuses a v2 call without settled holdings. The
two-session `PaperV4StageAdapter.run` test publishes and reads all four v2
families per session, restores the previous action book, and retries the same
immutable chain. It rejects a gap in decision sessions before publication.
Research requests v9/v10 and paper template v3 route this adapter through the CLI.
The paper window is declared separately from the training/validation window;
its governed market, event, action-calendar and execution-facts inputs must
agree on the paper sessions. The same builder supports v4 shared-kernel drafts
and v4 owning stores; request v12 selects `PaperExecutionKernelV4StageAdapter`.
For v4, planning uses decision-close NAV while execution uses action-settled
opening cash/holdings and execution-open prices, so cash paid and shares listed
on the execution session cannot leak into the prior target-sizing NAV.

`execution/market_source.py::PublishedPaperV4MarketData` now reads a whole-window
`corporate_action_events` panel and a separate owning `calendar` dataset through
their owning store, and reads the complete execution-facts dataset through
`ExecutionFactsStore`. It requires the owning calendar and execution-facts dates
to match every governed paper session and all dataset windows to match the
paper window. It exposes the panel-listed rights and special-action
exclusion instruments to the order planner, and constructs the entitlement
book. Its event-panel binding has the v4 backtest shape. Calling the v1
`corporate_action_binding` path raises a contract error, so the existing v1
paper stage cannot silently run with v4 semantics. Requests v9/v10 wire this source
into the v2 stage; independent quality review remains required.

`MarketDatasetPublisher.read_manifest` validates each paper market family against
its schema, recomputes the manifest digest and content generation, and checks
the requested partition date. `read_partition_frame` rejects in-store symlinks,
checks the Parquet byte digest and row/column metadata, and compares a calendar
payload's exact session list with its manifest. This protects the bindings
returned to the paper source from an altered market manifest or calendar frame;
the paper source reads the calendar frame before serving its session list.
The v2 config store now also reads the bound decision and execution bars,
governed paper calendar, and execution-day suspension snapshot before it
accepts a config; downstream v2 reads traverse that config. It requires the
paper calendar to equal the action calendar session for session, and each bar
partition's declared window to match that calendar. Both bars bindings must
name all eight paper execution fields, and the partition payload must also
contain `instrument`. The v2 result store also replays each fill from the
bound execution-day bars, suspension snapshot, reviewed rights exclusion set,
published order plan and opening cash independently settled from the initial
or preceding state; a rehashed, signed result with a self-consistent but
different execution price or inflated opening cash fails publication and
readback. The same settlement function is used by result and state validation;
the continuation test covers a dividend becoming spendable on its pay session.
This replay uses the bar price bands; execution-facts price limits are not yet
cross-checked against those bands. The unimplemented v2 stage must still use
the bound bytes when producing fills and NAV.

The four paper `.v2.json` schemas (`execution_config`, `order_plan`,
`execution_result`, `paper_portfolio_state`) define a separate lineage with the
v4 event-panel, owning-calendar and execution-facts binding shapes, separate
decision-session and execution-session bars bindings, and the six fixed company-action timing rules
already used by the v4 backtest.
Continuation bindings name `paper_portfolio_state_v2`, and a new state binds
`execution_result_v2`. The state carries the closed action-book snapshot,
session action ledger, spendable cash, both pending claims, holdings value and
NAV. The v2 state also carries sorted per-instrument `valuation_prices` for
every held name or outstanding stock claim, so a later suspended session can
recover the prior marked price without trying to infer individual prices from
one aggregate claim value. The v2 state reader checks held market values and
stock-claim value against those prices, then reads bound execution-session bars,
execution facts and the prior state price list to reproduce the v4 suspended
ex-date and carry-forward valuation rule (`execution/v4_valuation.py`). A
forged price list therefore fails even when its internal sums reconcile.
`ModelContractLoader.validate` dispatches each paper family by
`contract_version`, checks the action-book checksum and panel/date binding,
reconciles recorded shares with same-date ledger rows, and checks claim totals
and `NAV = cash + cash claim + stock claim value + holdings value`. These are
manifest-level checks; market-price and event-schedule verification still need
the owning v2 reader. V1 fixtures retain their original schema and identity.
The legacy stores still publish and read only v1 under their v1 review
policies. They reject v2 publication before risk or quality side effects and
reject manually inserted v2 manifests on read. The separate
`ExecutionConfigV2Store`, `OrderPlanV2Store`, `ExecutionResultV2Store` and
`PaperPortfolioStateV2Store` publish into versioned directories under active,
passed-only v2 review policies. Their read paths verify the signed report,
upstream versioned partition, action panel, owning calendar, execution facts,
and bound paper market/calendar/suspension partitions; result reads
recompute frame aggregates and closing cash, and state reads replay the closed
action-book snapshot, require the complete session action ledger, and reconcile
cash, NAV and holdings value with the result, holdings payload and bound market
valuation. The v2 state publisher and reader also reconstruct the one-session
transition from the config's initial holdings or the verified predecessor state:
they settle due cash and listed shares, expire prior T+1 locks, check filled
sells against day-open sellable inventory, apply fills and fees to cost basis,
then compare each closing holding, record-date entitlement and action ledger.
An initial state must start on the first session of its bound action calendar;
continuation must use a predecessor closed on the decision session, followed by
the next governed execution session. A later initial start cannot reconstruct
earlier entitlements from the v2 initial-state contract and is rejected.
`tests/test_paper_execution_v2_stores.py` demonstrates that a self-consistent
but incorrect average cost, buy lock or rehashed record-date entitlement is
rejected before publication or transition acceptance. A test-mode
review key supports engineering verification only; production mode rejects it.
Research request v9 now routes the directly tested v4 stage adapter, and the
evaluation subsystem can compare a published v2 paper chain with a published
v4 backtest across fills and account balances. The full research execute path
and raw market/facts/cost parity remain to be verified before a strategy
comparison. The bound execution-session bars have an owning read; v1 paper
contracts and readers keep their original accounting.

## Multiple Implementations / Entry Points

### Version 3 raw execution replay

`BacktestEngine.run` dispatches v3 to `backtest/engine_v3.py`; v1/v2 retain
their existing prices, defaults, accounting and published schemas. Both config
and result have new `.v3.json` contracts. The quality-policy binding remains
`backtest_config_v1` / `backtest_result_v1`, with a fresh signed subject for
each actual v3 artifact. A v1 cash-only result still refuses undefined Sharpe;
v3 represents it as `null`, preserving the original contract.

The research adapter and `scripts/publish_backtest_config.py --contract-version 3`
read the canonical raw `bars_daily/v2` partition set through its owning reader,
including manifest, schema, quality-report and byte checks. Adjusted prices
remain model/label inputs; they are not v3 execution prices. The governed
calendar must match the complete raw window. A missing tradable open is a data
error; explicitly suspended holdings carry their last usable close.

`scripts/publish_backtest_execution_facts.py` archives an offline Parquet table
via `ExecutionFactsStore`. It requires source identity and a source-approval
reference; that reference alone is not independent approval. The external
config review binds the table's generation, manifest, byte and logical hashes.
No vendor or historical-status adapter is selected by this publisher.
Rows have unique date/instrument keys, timezone-aware visibility no later than
09:30 Shanghai, board, historical ST/suspension flags, explicit unlimited/limited
status, published upper/lower bands, limit reference, raw prior close, minimum
buy/increment/sell lots, and nullable industry. No historical rule is inferred
from today's status, an instrument prefix or a universal percentage. Per-order
evidence records the reference-price adjustment relative to raw prior close.
Raw opens outside the published band fail, and assumed execution prices after
slippage/impact must also remain within that band.

Execution is chronological: a T-close target uses the prior NAV and T+1 raw
open; sells precede buys, only day-start inventory is sellable, then the day is
marked at close. Explicit prior-session-volume participation and fill-rate
multipliers permit partial fills on either side. Cadence counts calendar
sessions from the first decision, and actual gross one-way turnover is bounded
as gross traded notional / (2 × prior NAV). Source lots and minimum buys apply
after all clipping; full odd-lot liquidation cannot bypass blocking guards.
Unfilled quantities and each clipping reason are retained.
An odd residual can be liquidated in full when raw participation and turnover
budgets cover every share; a smaller partial sale still follows the sell lot.
The v3 research adapter re-reads each signed target-weight manifest and payload
and compares them with the in-process handoff before using them. Its corporate
action exclusion covers the entire bound backtest window.

Costs include slippage on both sides, linear/square-root participation impact
with an explicit cap, minimum commission per filled order, and sell-only stamp
duty. Commission/stamp use executed notional and half-up cent rounding; zero
fills pay no fee. Buys are clipped using quantity-dependent actual payment.
Single-name, industry and cash checks use projected opening NAV after costs;
industry limits require visible classifications for every relevant holding.
Passive close-price moves can breach a budget; daily evidence and summary
count those breaches. There is no claim of forced liquidation or guaranteed
close-time risk compliance. v3 continues to exclude corporate-action names for
the full window; v4 supports the reviewed dividend ledger described above and
still excludes rights-issue instruments. These are assumed daily fills, not
market calibration or broker evidence.

On a buy, single-name and industry checks test every held position against the
projected NAV. A passive breach already present in the opening portfolio can
therefore block all buys for that session, including an otherwise unrelated
name. The daily `risk_budget_breached` field reports the resulting end-of-day
state; it is distinct from the buy-side rejection reason.

`scripts/evaluate_portfolio_exposures.py` reads the reviewed v3/v4 result and raw
price/fact bindings, rebuilds actual shares from fills and reconciles their
close-marked value with the equity curve. For v4 it also replays cash and stock
receivables and reconciles their NAV value before reporting economic exposure.
It reports end-of-day single-name, industry and cash concentration plus a
prior-session turnover liquidity proxy; missing classifications and prior
liquidity remain explicit. When an ex-date close is unavailable for a suspended
holding or stock claim, v4 uses the published limit-reference price for action
valuation and saves it for later suspended sessions. Ordinary suspended days
use the saved last close.
This is a
read-only diagnostic, documented in
[training-evaluation.md](training-evaluation.md#actual-portfolio-exposures).

Cost/capital diagnostics and their CLI are documented in
[`training-evaluation.md`](training-evaluation.md#cost-and-capital-stress).
Tests exercise the actual research backtest adapter, signed stores and result
readbacks without an adjusted-price store. Source and result tampering fail
closed. See `tests/test_backtest_v3.py`, `test_backtest_execution_facts.py` and
`test_backtest_stress.py`.

The read-only `scripts/reconcile_paper_backtest.py` compares a reviewed paper
execution result with the next-session fills from a reviewed backtest using
the exact same published target-weight identity. Its window mode requires one
paper result per backtest decision date, checks all published execution pairs,
and rejects omitted dates or extra backtest fills. It reads the paper config
and order plan as well as the result, and reports unmatched orders and quantity,
price and fee differences against explicit budgets. It does not change paper
state or backtest artifacts, and it does not infer real fills; see
[training-evaluation.md](training-evaluation.md#paperbacktest-fill-reconciliation).

For the domestic-individual chain, pass `--account-version 5`,
`--paper-tax-review-json` and ten explicit v5 account budgets. The comparator
replays the paper result/state, tax ledger and opening debit against the v5
backtest. The backtest's canonical raw price set and the scoped paper-market
bars can have different set digests; they are accepted only when every scoped
paper partition records the exact canonical generation and data checksum, the
paper Parquet is read back, and the two cover the same sessions. The explicit
`--read-cache` option may reuse a paper record only after its first full
validation in the same read-only process; review-file revision is part of the
cache key. It is a performance option for immutable replay inputs, not a waiver
of store validation.

`--paper-execution-version 3` retains the legacy v3 paper route. Use
`--paper-execution-version 4` to select the shared-kernel v4 stores. The
comparator still replays every result/state pair through its owning store and
checks the exact market, facts, action and tax bindings. For legacy paper,
all-or-none planning and fee reservation can legitimately differ from
execution-time clipping. Shared-kernel v4 uses the same capacity, price, fee,
impact and cash rules as the backtest; its 2026-11-29 diagnostic therefore set
zero unmatched-order, requested/filled-quantity and execution-price budgets,
with only `1e-6` CNY numerical budgets for aggregate fee and account fields.

The annual runner publishes `execution_open_replay` configs for direct
comparison: plan limit bounds come from bound execution-day facts and the fill
uses the next-session open. `decision_close_estimate` remains supported and is
an intentional different simulation; using it while comparing against an
open-priced backtest produces a known first-session price mismatch.

- **Two risk decision scopes.** Portfolio metrics (`gross_exposure`, `single_name`, `top_n`, `industry`, `turnover`, `cash_reserve`) and order metrics (`notional`, `participation`, `insufficient_cash`, …). A policy must declare the scope the caller evaluates with, and a scope mismatch is rejected.
- **Two independent risk gates:** publication (`PortfolioPublicationRiskGate`, allow/warn only) and order submission (`RiskPolicyOrderSubmissionSource`, allow/warn/resize). A decision signed for one is not reusable for the other.
- **Research-chain paper stage.** `contract_version` 3 and 4 remain intentionally non-executable aliases; v5–v12 execute with `paper_execution` before `result_reconciliation` (`src/uq/research_chain/runner.py` `_validate_plan`). V9/v10 use the v2 paper stores, v11 uses v3 tax-aware stores, and v12 uses the shared-kernel v4 stores and paper template v5. V7 and later retain the signed stage-plan digest because the stage order did not change.
- **Independent-calendar opt-out.** `--skip-independent-calendar` records `independent_source: not_checked` with `cross_check_result: skipped`, never a fabricated `agreement` (`src/uq/execution/market_dataset_publisher.py:50`).
- **Offline paper market continuation.** `scripts/publish_market_datasets.py --from-published-calendar` reads and checksum-verifies the exact calendar already in `--market-dataset-root`, makes no vendor calendar request, and checks every requested canonical source partition and its quality report before writing bars or suspension snapshots. It preserves the calendar's recorded cross-check result. Suspension snapshots derived only from canonical `status` record `reconciliation_source: not_checked`; a separate `suspend_d` reconciliation is not implied by that field. Missing or corrupt late-session canonical input rejects publication before the first new partition.

## State and Data Contracts

The research backtest's whole-window calendar, suspension and corporate-action
inputs are published by `BacktestMarketDatasetStore` under
`backtest_market_data/dataset=<generation>` (the owning-store details are in
[`research-chain.md`](research-chain.md#two-market-data-stores-two-layouts-not-one)).
Current publications use `backtest_market_dataset.v2.json`: generation identity
includes the window, dataset type, ordered rows with missing values normalized to
JSON null, column dtypes and the `rows-null-normalized-dtypes-v2` profile. The
reader still accepts v1 manifests with their original identity rule, and it
recomputes v2 generation identity from the checksum-verified Parquet frame.

Risk families (`risk_policy`, `risk_event`/`risk_run`, `risk_state`, `risk_decision`, `risk_exception`) are immutable manifests under `$ROOT/<family>/generation=<id>/manifest.json`, plus one canonical serialization shared by every file artifact (`src/uq/risk/contracts.py:52`). Paper families (`execution_config`, `order_plan`, `execution_result`, `paper_portfolio_state`) follow the same pattern at `src/uq/execution/stores.py`.

Research-chain reconciliation scopes paper-store path indexes to a single
readback operation, checks the directory inventory again on exit, and refuses
missing, ambiguous or changed generation paths. Each indexed read still checks
the manifest identity, signed quality report and, where present, payload
checksum and shape;
ordinary standalone reads continue to locate each generation independently.

A `ConfigPublicationBinding` is single-use: once it has authorized a config publication, a second call raises, so one risk decision cannot license two publications.

## Constraints, Failures, and Compatibility

- New post-hoc evaluation lives in
  [`training-evaluation.md`](training-evaluation.md). It compares two published
  backtests only when cost, execution, market and universe bindings match, then
  archives recomputable excess/IR/win-rate/drawdown diagnostics. It does not
  change the backtest-v1/v2 result summaries or grant publication/order approval.

- Everything here is deterministic and replay-oriented: no broker, no live stream, no network, no credentials. Fill prices are assumed prices, and results say nothing about real liquidity or slippage (`docs/layer-architecture.md` §3).
- A suspended instrument is skipped with its own status, never priced at 0. An earlier defect passed `execution_price=0.0` into the risk engine, which then refused the entire gated backtest.
- Fail-closed ordering matters: the risk gate is evaluated *after* the suspension short-circuit, so a suspended name cannot crash the risk path.
- Publishing a risk decision or config requires an approved, in-effect policy whose digest chain resolves; a test-mode Ed25519 key is rejected in `UQ_RUNTIME_MODE=production` (`src/uq/runtime.py:34`).

## Verification Evidence

- The offline paper-market worktree based on HEAD `606562920dd306067d71550400ff25cd46f7cd99` passed `tests/test_publish_market_datasets.py` (10 cases), `.venv/bin/python -m pytest --tb=short` (1,996 passed, 44 skipped), and Qlib-environment targeted paper-market/v11 CLI tests (26 passed). A new isolated 2022–2023 diagnostic market root published and read back 424 canonical-byte-identical bar partitions (2,151,086 rows) and 424 canonical-status suspension partitions (173 rows); the latter declare no `suspend_d` reconciliation. The earlier root with a false reconciliation-source label is excluded from subsequent bindings. No complete v6 action panel, issuer tax review or release certification is implied.
- The 2026-11-25 direct v5 stage worktree based on HEAD `78f411be3fd53b0a820b3ceae0ce7b266a23d0cf` uses `tests/test_paper_v5_stage_adapter.py` to publish five synthetic v3 paper sessions through the owning stores, verify sale-day tax and next-day debit, retry the same chain, and refuse an altered review before publication. Targeted v4/v5 stage, Phase 5 and source-pin tests passed **11 cases**; the ordinary full suite passed **1,987 tests, 43 skipped, 389 warnings** (355.90 s). This is pre-commit synthetic evidence and does not execute a research request or a real annual account.
- On the 2026-11-29 worktree based on HEAD `3394be843ecbc91aa978f744633d4bf12bf3ae9a`, real two-model 245-session paper replay produced 244 decisions and 976 owning-store bindings per model. The strict 244-pair v5 reconciliation completed with maximum execution-price gaps of 2.29 bps (LightGBM) and 2.15 bps (linear), while correctly remaining `exceeds_declared_budget` because paper all-or-none fee-aware plans and backtest cash clipping/liquidity behavior differ. Ordinary full tests passed **2,099 tests, 44 skipped, 389 warnings** (322.97 s); the Qlib full suite passed **2,142 tests, 1 skipped, 454 warnings** (531.84 s). These are diagnostic results and local suites, not release certification or live-fill evidence.
- On the current worktree based on HEAD `e4b673186929a56bfa6235f809199f2403ed1357`, the v3 488-partition targets drove 249-session shared-capital v5 results for both models under the same configuration, execution facts, whole-window corporate-action/tax review and terminal claim checks. LightGBM and linear generations `2f907c61…`/`5a449ff6…` read back successfully; both 249-session NAV attributions and the 100m/10m/1m stress grid reconciled. The local suites passed `2110 passed, 44 skipped, 389 warnings` and `2153 passed, 1 skipped, 454 warnings`. This remains diagnostic evidence: the window is 249 sessions, capacity is not market-calibrated or certified, and the prior paper v3/v5 execution-model difference remains.
- On the 2026-11-29 shared-kernel worktree based on HEAD `604f8e8e4aa3a7c3ef2dbf92a9efd976e828139a`, targeted kernel/v4-store/request-v12/preflight/reconciliation tests passed. Full local suites passed `2135 passed, 44 skipped, 389 warnings` in 396.37 s and `2178 passed, 1 skipped, 454 warnings` in 602.23 s. Commit `a70f3bf…` then passed exact-SHA CI `46277651739`: all 10 dev+real cells, four Qlib cells and F4 succeeded.

The prior paper/backtest semantic gap is closed for the versioned v4 route:
`execution_config.v4`, `order_plan.v4`, `execution_result.v4`,
`paper_portfolio_state.v4`, paper template v5 and research request v12 use the
shared kernel without changing v1-v3 artifacts. The 2026-11-29 real two-model
run reconciled 244 decision dates and 6,603 linear / 6,350 LightGBM orders with
zero unmatched orders, zero requested/filled quantity gaps and zero execution
price gap. Aggregate fee differences were `3.69e-12` / `3.57e-12` CNY and the
largest cash/NAV differences were `8.15e-10` / `1.28e-9` CNY, all inside the
explicit `1e-6` numerical budget. This remains a deterministic simulation
diagnostic and test-key engineering evidence, not a live-fill or production
quality attestation.
- The 2026-11-25 v3 tax-aware paper owning-chain worktree based on HEAD `02285886b62501c155bf415f14c476258b219c90` passed `tests/test_paper_v3_stores.py`, the v2 compatibility suite and v3 schema suite (**19 passed**). The ordinary full suite passed **1,985 tests, 43 skipped, 389 warnings** (299.01 s). Four synthetic sessions publish and read back config, plan, result and state; a reidentified tax-ledger forgery is refused. This is pre-commit synthetic evidence, without a v3 research route, real annual account or release certification.
- On the 2026-11-21 uncommitted worktree based on HEAD `9f6397a74005965726b7d9b88d085f1efaeae21f`, `tests/test_publish_backtest_market_data.py` covers review-v4 source ID, notice date, rate, zero cash, unused decisions, source-byte tampering, immutable dataset-v5 publication/readback and retry. `tests/test_backtest_v4_corporate_action_engine.py` drives the v5 binding through v4 accounting and verifies zero cash plus stock receivable. The adjacent publisher, backtest, paper, benchmark and research-entry suites passed 95 cases; `.venv/bin/python -m pytest` passed **1868 cases, 42 skipped, 329 warnings** (204.49 s). Issuer notice facts and local PDF hashes for all 36 TDX-agreed pure-share keys are recorded in `docs/trading-grade-m1-execution-fact-audit.md`; no real complete-window event panel or historical-vintage certification has been published.
- On the 2026-11-20 uncommitted worktree based on HEAD `9f6397a74005965726b7d9b88d085f1efaeae21f`, `tests/test_publish_backtest_market_data.py` now uses real canonical v1 manifest fixtures and covers rejection of tampered Parquet before any window publish, a self-consistent wrong schema pin, and rejection of a modified v2 bound quality report. A read-only local pass verified 267 OOS partitions and 1,363,278 rows in each of the v1 and test-key v2 roots. `.venv/bin/python -m pytest` passed `1859` tests with `42` skips and `329` warnings; Qlib and the release matrix were not run for this input-read change.
- The 2026-11-20 source-null refinement in `tests/test_publish_backtest_market_data.py` first reproduced the old rejection for explicit zero stock distribution with blank component fields, then passed with four positive/negative variants. The ordinary full suite on HEAD `9f6397a74005965726b7d9b88d085f1efaeae21f` plus the uncommitted worktree passed `1856` tests with `42` skips. Real OOS panel construction remains blocked by pure-stock cash blanks and special reorganization events; no release or historical PIT certification was run.
- V4 market publisher adjustment coverage: `tests/test_publish_backtest_market_data.py` covers missing events, suspended-bar gaps, pre-window record dates and rejection before partial dataset publication. A read-only local 2025-06-06/09 probe using published dividend partitions and canonical price frames rejected the known missing `001323.XSHE` event. The final ordinary full suite on the 2026-11-20 uncommitted worktree passed `1852` tests with `42` skips; Qlib full suite and release certification were not run.
- Portfolio/backtest: `tests/test_portfolio_layer.py` (including score-weighted v2), `tests/test_portfolio_backtest_contracts.py`, `tests/test_backtest_layer.py`; v7 model routing and v8 risk-parity routing: `tests/test_research_v7_lightgbm.py`, `tests/test_research_v8_risk_parity.py`, `tests/test_portfolio_risk_model.py`.
- Risk: `tests/test_risk_control_plane_phase0.py`–`phase4.py`.
- Paper execution: `tests/test_paper_execution_contracts.py`, `tests/test_paper_execution_phase1.py`–`phase5.py`, `tests/test_paper_execution_market_source.py`, `tests/test_publish_market_datasets.py`.
- Portfolio v2 score weighting: `tests/test_portfolio_layer.py`; portfolio v3 risk-parity solver and data-store routing: `tests/test_portfolio_risk_model.py` and `tests/test_research_v8_risk_parity.py`.
- Historical verification at HEAD `2d713260eef73d595bf75bb1bd06899a8929dad1`: 1500 passed / 33 skipped and 1532 passed / 1 skipped. After v4 company-action work and review fixes, sequential full suites at HEAD `cd1befb4b5fcbe954e16aea148cc2332dbc1dc21` passed with `.venv/bin/python -m pytest` → 1563 passed / 33 skipped and `.venv-qlib/bin/python -m pytest` → 1595 passed / 1 skipped. The 2026-11-30 engineering implementation `0e8f625` passed exact-SHA CI/F4 run `46320689889`: all 10 dev+real/Qlib cells and F4 succeeded, and all 10 downloaded artifacts matched the commit, result and expected lockfile. On the final source-pin-refreshed tree, the ordinary suite passed 2153 tests with 44 skips and the Qlib suite passed 2196 tests with one skip. Qlib and pandas emit existing dependency/deprecation warnings; no broker/live execution evidence exists, and historical vendor-vintage/PIT inputs remain separate from the deterministic replay tests.
- An earlier reviewed worktree based on HEAD `22d2121c2eeab5c6b4b792dcfce7dc388b50b56b`: `.venv/bin/python -m pytest` → `1651 passed, 34 skipped`; `.venv-qlib/bin/python -m pytest` → `1684 passed, 1 skipped`. These are local full-suite results, not release-matrix certification.
- The 2026-11-07 uncommitted worktree based on HEAD `9f6397a74005965726b7d9b88d085f1efaeae21f` ran the continuous/benchmark suites with `39 passed` and `.venv/bin/python -m pytest` with `1703 passed, 38 skipped`. V4 cross-fold receivables and terminal claims use synthetic reviewed inputs; no live event panel, Qlib full suite or release matrix was verified in this change.
- Research-chain paper integration: `tests/test_paper_execution_research_integration_phase0.py`–`phase3.py`, `tests/test_paper_execution_research_stage_runner.py`, `tests/test_paper_execution_research_integration_evidence.py`, `tests/test_paper_execution_research_integration_release.py`.
- Golden identity vectors: `evidence/paper-execution/phase-0/identity-golden-vectors.json`, consumed by `tests/test_paper_execution_contracts.py`.

## Unknowns and Pending Confirmation

- `UNKNOWN`: whether any paper result has been reconciled against a real broker or market outcome. By design it has not; the layer is a deterministic replay and must not be read as execution evidence.
- `UNKNOWN`: production real-time execution risk. It is explicitly deferred until an execution layer exists (`specs/architecture.md` §11.7), and no date or owner is recorded in the repository.
