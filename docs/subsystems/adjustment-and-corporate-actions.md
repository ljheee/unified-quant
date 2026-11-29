# Adjustment Factors and Corporate Actions

> Current behavior reference. Dividend empty-response evidence added on `2026-11-25` against the uncommitted worktree based on HEAD `20b67ee2b5cfd8ff355438f3a80072ecfb7c5c2d`; earlier measurements retain their original pins. The 2023-01-01..2026-04-18 announcement-date replay completed with 1,204 queried dates and no drift; the 2026-04-19..2026-10-30 tail also completed. The six-name 2024-2026 live TDX/Tushare pilot agrees after float32 and pure-share comparison fixes; full-universe source reconciliation remains pending. Actionable derivation still selects exactly `实施`. Based on source code, configuration, tests, and documented measurements; unverified items are marked `UNKNOWN`.

## Responsibilities and Boundaries

This subsystem turns raw corporate-action/disclosure data into a governed **adjustment factor** lineage that the factor layer can bind, and publishes it as an immutable snapshot. It owns: event ingestion and normalization, exchange-shape event derivation, the cumulative factor chain, and the two-source event reconciliation gate.

It does **not** own raw OHLCV ingestion (`docs/subsystems/ingest-and-canonical-store.md`), factor computation over adjusted bars, or the research-chain binding resolution. It does not decide trading behaviour.

Two lineages exist with the same semantics (multiplicative basis, anchored to 1.0 at the latest session) and different provenance — they are recorded separately rather than merged:

| Lineage | Event source | Producer | Published snapshot version |
| --- | --- | --- | --- |
| `adj_factor.exchange_v2` | Tushare `dividend` disclosures mapped to exchange XDXR shape, only `div_proc == 实施` records | `src/uq/market/adjustment_chain.py:292` `build_adjustment_chain` | `3` |
| `adj_factor.derived_v1` | TDX `xdxr` — exchange-native events, no announcement mapping | `src/uq/market/adjustment_chain.py:396` `build_tdx_adjustment_chain` | `5` |

The TDX chain is a first-generation lineage, **not** a continuation of a `derived_vN` numbering that counts announcement-derived revisions (`docs/user-guide.md` §5.2).

## Authoritative Sources

| Fact | Authoritative path |
| --- | --- |
| Snapshot schema versions and consumable lineage set | `src/uq/contracts/adjustment_snapshot.py:48` `SNAPSHOT_SCHEMA_BY_VERSION`, `src/uq/contracts/adjustment_snapshot.py:80` `CONSUMABLE_FORMULA_VERSIONS` |
| Derivation rules and fail-closed conditions | module docstring `src/uq/market/adjustment_chain.py:1`, then `src/uq/market/adjustment_chain.py:119` `implemented_events`, `src/uq/market/adjustment_chain.py:237` `_provider_check` |
| Event store (announcement-anchored, append-only) | `src/uq/contracts/dividend_events.py:181` `DividendEventStore` |
| Empty announcement response source store | `src/uq/contracts/tushare_dependency.py` `TushareDependencyStore` for `dividend`, `config/schemas/contracts/tushare_dividend_dependency_snapshot.v1.json` |
| Two-source event reconciliation | `src/uq/market/corporate_action_reconcile.py:165` `reconcile_instruments` |
| Ingest of TDX XDXR events | `src/uq/adapters/mootdx_source.py:116` `fetch_xdxr_events` |
| Adjusted-price production line | `src/uq/pipeline/adjusted_price.py`, schema `config/schemas/bars_adjusted.adjusted-v2.yaml` |
| Measured divergence documentation | `docs/corporate-action-validation.md`, `docs/user-guide.md` §5.2 |

`docs/corporate-action-validation.md` is the authoritative write-up of the measurement method and evidence grades; this page records mechanism and current gate behaviour only.

## Primary Runtime Paths

Production entry points are scripts, not the CLI:

The event store deliberately has no empty partition. A completed legacy `fetch_dividend_events.py` checkpoint records empty days as discovery only, without raw response bytes. The bounded `dividend` source endpoint now saves new zero-row responses as immutable, checksum-verified snapshots; `audit_dividend_tax_inputs.py --source-snapshot-root` reconciles these with nonempty event partitions day by day. A retrospective complete-day result does not establish point-in-time vendor vintage, an issuer tax decision, or complete economic event coverage.

1. `scripts/build_tdx_adjustments.py` — fetch `xdxr` for a symbol window, normalize, publish the event table.
2. `scripts/fetch_dividend_events.py` — write the announcement-anchored dividend event store and report the exact queried date window plus empty announcement dates. `--checkpoint` atomically records each completed query so a network interruption resumes from the last confirmed date.
3. `scripts/build_dividend_adjustments.py` — map disclosures to exchange events and derive the factor chain.
4. `scripts/publish_adjusted_window.py` — publish `bars_adjusted/adjusted-v2` partitions, deriving restated prices from vendor `adj_factor`.
5. `scripts/reconcile_corporate_actions.py` — the event cross-check gate. `--window-start`/`--window-end` filter both disclosure and XDXR events by effective ex-date; `--as-of` separately binds the announcement visibility cutoff.
6. `scripts/publish_adjustment_repair.py` — re-publish a complete source canonical line into a separate canonical-v2 root after applying one or more explicitly reviewed cumulative-factor segment repairs. It accepts readable v1 and v2 source manifests, verifies the whole source window before the first write, and records the repair document, evidence hashes, operator and approval reference in every output manifest.

Derivation must satisfy, and refuses to publish otherwise:

- only implemented (`div_proc == 实施`) records are applied; a `stk_div` that disagrees with `stk_bo_rate + stk_co_rate` out of tolerance, or an `imp_ann_date` after its own `ex_date`, or an `ex_date` that is not a bar session, fails closed (`src/uq/market/adjustment_chain.py:11`);
- the event store preserves non-empty `div_proc` values verbatim, including provider states such as `未通过`, `停止实施`, and `股东大会未通过`; they never enter an action schedule because consumers select exactly `div_proc == 实施` (`src/uq/contracts/dividend_events.py`);
- `cash_div_tax` (pre-tax) is used; a null pre-tax value fails closed rather than falling back to the after-tax field;
- Tushare per-share amounts are multiplied by ten for the exchange per-ten-share shape;
- rights issues (`peigu`/`peigujia`) are absent from the Tushare `dividend` endpoint, so they stay zero and the coverage gap is declared in provenance;
- the derived chain is cross-checked against the vendor cumulative `adj_factor`: `derived[t] == official[t]/official[last]` within tolerance, documented default `1e-3`, with divergence also reported as cash-per-share;
- non-zero `suogu` (share consolidation) is rejected rather than guessed, because consolidation reduces share count and folding it into the `1 + shares` denominator would produce an inverted ratio.

Snapshot publication dispatches on the manifest's own `snapshot_version` on the read side and on the declared lineage on the write side (`src/uq/market/adjustment_chain.py:357` `publish_adjustment_snapshot`), so a snapshot is always validated by the schema it names.

## Multiple Implementations / Entry Points

- **Two lineages, one consumer contract.** `CONSUMABLE_FORMULA_VERSIONS` is an explicit pair, not a wildcard; a reader accepts either and a snapshot records which one it was declared against. v2 and v3 snapshots (both `exchange_v2`) are equally consumable because the v3 change widened the instrument pattern to `.XBSE`.
- **Adjusted-price producers.** `src/uq/pipeline/adjusted_price.py` is the only producer of `bars_adjusted/adjusted-v2`; the legacy `src/uq/exporters/qlib.py` is explicitly deprecated and outside the model-layer accepted publication path.
- **Event reconciliation.** `scripts/reconcile_corporate_actions.py` reads the disclosure side from the *already published announcement store* (the same records the derived chain consumes) and the TDX side from `xdxr`; any divergence exits 1. This is a gate, not a log.
- Version numbers 4 and 5 are meaningful: 4 was used during development for the TDX lineage, deleted before release, and is deliberately retired rather than reused (`src/uq/contracts/adjustment_snapshot.py:45`).

## State and Data Contracts

Snapshots carry: instrument, session/effective-date table, the raw exchange events CSV, a checksum over the event table, `formula_version`, and `snapshot_version`. Choosing a generation uses `select_visible_generation`, whose lineage gate keeps a snapshot whose formula is not consumable from being read as current.

The event store is content-addressed and append-only; revisions are keyed by content, so byte-identical revisions collapse rather than duplicating a revision number.

## Event-table replay: what is compared, and against which instruments

`src/uq/factors/adjusted_price.py::verify_against_events` replays the event table against
the adjusted frame and compares **jumps, never levels** (derivations anchor the cumulative
factor at different points, so two correct implementations differ by a constant scale).

`events` accepts two shapes, and the distinction is load-bearing:

| Shape | Behaviour |
| --- |
| carries an `instrument` column | split by instrument; each instrument is replayed against **its own** events only |
| no `instrument` column | the table is treated as the events of **every** instrument in the frame |

A flat table replayed against every instrument is a false-failure machine: an instrument
with no corporate action has a flat factor *by right* (62 of 5059 real names), yet a foreign
ex-date would demand a jump it never made. The flat shape therefore remains valid only for
a single-instrument frame — which is what the production caller passes
(`src/uq/factors/engine.py:300` takes an instrument-agnostic table). `pandas`' `indicator`
is not used here; scoping is an explicit column filter over the instrument's spellings.

`checked_events` / `skipped_events` are returned for audit. **Unverified**: whether any
caller consumes `checked_events` today — the adjusted-window publisher records
`skipped_events` only (`scripts/publish_adjusted_window.py:292`).

## Constraints, Failures, and Compatibility

The annual factor-precision auditor has a complete-window mode in addition to
the legacy fixed diagnostic. It scans every adjacent canonical partition in a
requested window and admits an edit only when the factor delta is at most
`0.0010000001`, the previous raw close equals the next raw pre-close, and no
implemented dividend lies between the dates. The 252-session diagnostic found
753 such rows, including `000998.XSHE` on 2024-01-02. A separate 10% jump in
`600610.XSHG` had no matching raw-price ex-right gap or implemented dividend and
therefore remains unexplained. A CNINFO query covering 2023-12-20 through
2024-01-05 found only a restructuring-review suspension and risk-related
announcements; the 2023-12-30 and 2024-01-02 notices explicitly say the share
purchase and supporting fundraising remained uncompleted. Their PDF SHA-256s are
`09b8bbc88ddfc8af7266c18eaa62ab4d600eca02e13f74c1f69de2ff73400b0b`
and `d305ca10d5191d39850302ac1491a42fb9e2542f96e6e720cac7763b8cb55016`.
Combined with the unchanged 9.39 raw pre-close and absent TDX XDXR event, this
supports a vendor-factor defect inference. After the maintainer approved the
segment-level replacement policy on 2026-11-29, the reviewed repair scales the
entire observed post-event segment instead of patching one day. The source
partition and all raw prices remain unchanged; only `600610.XSHG.adj_factor`
changes in a new isolated canonical-v2 lineage.

An external cross-provider check strengthened that conclusion. Eastmoney raw and
back-adjusted, Tencent back-adjusted, and Sina raw series all show 9.39 to 9.51
(+1.278%) without a 10% step; the B share 900906 has no matching step. The 2022
and 2023 annual distribution plans both state no cash distribution and no
capital-reserve conversion, while the only nearby restricted-share listing
changed float supply without changing total shares. Tushare documents
`adj_factor` as vendor-produced rather than exchange-published. The evidence is
therefore **vendor-specific abnormal relabeling**, not an ex-right event. A safe
repair must normalize the complete factor regime or use an approved replacement
source; a one-day patch is forbidden. The v2 evidence record is
`data/trading-grade-history/reports/issuer-600610-20240102/v2/crosscheck-v2.json`
with SHA-256
`1bb541da83500f2ebdae0550cbdd95b430e2bde8a9be98622f9dfe73feb0ac4e`.

A second complete-window preflight then found `603081.XSHG` changing from
`1.0698` to `1.0617` on 2024-01-02. Its Tushare raw `pre_close` equals the
previous close, Eastmoney raw/back-adjusted, Tencent back-adjusted and Sina raw
series remain continuous, and the active TDX server returned no same-day XDXR
event. The reviewed repair applies the reciprocal constant scale from
2024-01-02 forward, restoring `1.0698` while preserving later legitimate event
ratios. The report
`data/trading-grade-history/reports/issuer-603081-20240102/crosscheck-v2.json`
has SHA-256
`0cd9782903628293ec949ebcab2c9b46d6c01ec9badbd14ecff21523a797fb8b`.
The combined repair document has SHA-256
`d5d995564f235b006146edce4a7c652c7eb33496599fcbf46902e14c26288632`.

The repair publisher enforces these rules before writing:

- the baseline must be the immediately preceding published session, and its
  declared factor must still match the source;
- every published session in the declared segment must contain exactly one
  target row with a finite, positive factor;
- the replacement anchor must equal the declared baseline and must differ from
  the anomalous vendor value at the segment start;
- every evidence path must exist and match its recorded SHA-256;
- all rows outside each active target/segment, every raw-price/non-factor field,
  and every non-target instrument must remain exactly equal;
- output publication is a complete canonical-v2 republish, never an in-place
  partition edit. Existing outputs are reused only after governed readback and
  full frame, lineage and fingerprint equality.

The 253-partition 2022-12-21..2024-01-04 annual diagnostic preflight and
publication both reviewed six target rows (two instruments across three
post-boundary sessions). A rerun re-read all 253 output generations and changed
nothing. The resulting 252-session v5 market panel and execution-facts build
completed successfully; execution facts remained generation `e4e3096f…` and
1,195,882 rows because they consume raw prices and pre-closes, not the adjusted
factor.

The 2026-11-29 incremental audit and tax-supplement focused tests passed,
including a complete two-session window scan and tampered supplemental issuer
URL rejection. The ordinary full suite passed 2,101 tests with 44 skips; no
Qlib-specific code was changed by this increment.
- **Semantic changes require a new snapshot version.** Documented precedents: v1→v2 for a factor-basis change, v2→v3 for the `.XBSE` pattern widening, v3→v5 for the TDX lineage. Each older version stays readable and keeps rejecting what it rejected, so existing partitions are never silently relabelled.
- **Tolerance is physical, not arbitrary.** The exchange publishes ex-right reference price at 0.01 CNY resolution and providers publish `adj_factor` at four decimals, so a purely relative jump tolerance consumed up to 89 % of the `1e-3` budget on a measured low-priced name and outright rejected a legal one. The gate now adds a floor of `tick / previous_close` (`src/uq/pipeline/adjusted_price.py`), which absorbs rounding without masking a genuine drift.
- **Structural gaps are declared, not counted as failures.** Because Tushare carries no rights-issue fields, `peigu`/`peigujia` `amount_diverged` rows only state that the disclosure side lacks the data; `fenhong`/`songzhuangu` divergences are the real two-source disagreements. For the audit only, an implemented pure-bonus/transfer disclosure with both cash fields absent and explicit share rates is mapped as zero cash plus its share amount; this keeps factor-production's stricter cash-field rule unchanged. Ambiguous or dirty disclosures remain `uncovered` or `refused` and are not silently dropped.
- **XDXR amount comparison follows the provider's numeric precision.** `mootdx` decodes TDX amount fields from IEEE-754 binary32 and exposes them as Python floats; the reconciliation first compares both amounts after binary32 projection, then applies the configured absolute tolerance (default `1e-6` per ten shares). This prevents values such as Tushare `50.28` and TDX `50.279998779296875` from becoming a false divergence while preserving materially different values.
- **Current bounded live pilot.** On 2024-01-01..2026-10-30, all six instruments agree. 300750's apparent cash-amount differences disappeared after binary32 normalization. 688766's 2024-06-06 transfer reconciles (Tushare 0.4 per share = TDX 4.0 per ten shares) under the explicit pure-share mapping; the zero-cash assumption and date are included in the report. This is a six-name pilot, not a full-universe audit.
- **Beijing exchange reality.** TDX does not publish BSE events through the path that was originally assumed; that assumption was overturned by measurement (`cr.md` §8.44), and a dividend-store fallback exists for instruments TDX does not cover.

## Verification Evidence

- Current reviewed worktree based on HEAD `22d2121c2eeab5c6b4b792dcfce7dc388b50b56b`: `.venv/bin/python -m pytest` → `1651 passed, 34 skipped`; `.venv-qlib/bin/python -m pytest` → `1684 passed, 1 skipped`. These local full-suite runs are not release-matrix certification.
- Adjustment-focused suites: `tests/test_adjustment_chain.py` (incl. the TDX lineage, v5/v3 mutual exclusion, consumption tests), `tests/test_adjustment_snapshot_runtime.py`, `tests/test_adjustment_cash.py`, `tests/test_adjustment_events.py`, `tests/test_build_tdx_adjustments.py`, `tests/test_corporate_action_reconcile.py`, `tests/test_reconcile_corporate_actions.py`, `tests/test_publish_adjusted_window.py`, `tests/test_adjusted_price_pipeline.py`.
- Segment-repair coverage: `tests/test_adjustment_segment_repair.py` locks
  evidence drift, replacement/baseline anchoring, immediate-session baseline,
  per-session target coverage and the "only target `adj_factor` may change"
  boundary. `tests/test_publish_adjustment_repair.py` locks complete v1-input
  republishing, late-window refusal before output creation, preflight-only
  behaviour and idempotent reuse. The two files passed 10 targeted cases.
- Snapshot-version coexistence is locked by `tests/test_gate_exit_contracts.py:300` `test_xbse_widening_lands_as_v3_not_an_in_place_edit` and by the v3/v5 mutual-exclusion tests in `tests/test_adjustment_chain.py`.
- The tick floor is locked by `tests/test_adjusted_price_pipeline.py:463` `test_the_tick_floor_absorbs_exchange_rounding_without_masking_a_drift`; removing the floor fails it.

## Unknowns and Pending Confirmation

- `UNKNOWN`: whether `suogu` ever carries a non-zero value in the TDX arrays this repository reads. The rejection is definitional (no consolidation formula is defined here) rather than statistical, and no measurement of the live column was possible without credentials — so no numeric claim is made.
- `UNKNOWN`: TDX coverage of Beijing-exchange events beyond the measured instruments. The earlier "TDX has no BSE events" conclusion was overturned once, so any per-specific claim needs its own probe with the correct command family.
