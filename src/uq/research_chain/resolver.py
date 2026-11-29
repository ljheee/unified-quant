from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from ..contracts.model_layer import (
    ModelContractLoader,
    RESEARCH_STAGE_ORDER_V1,
    RESEARCH_STAGE_ORDER_V3,
    research_contract_identities,
    research_stage_plan_sha256,
    research_stage_plan_v2_sha256,
    research_stage_plan_v3_sha256,
    research_stage_plan_v4_sha256,
    research_stage_plan_v5_sha256,
    research_stage_plan_v6_sha256,
    sha256_json,
)
from ..errors import ContractError
from .membership_input import verify_request_input_sets
from .contracts import (
    PublishedRequest,
    PublishedResult,
    PublishedState,
    StateSummary,
    research_request_schema_name,
    validate_research_layout,
    verify_stage_plan_review,
)
from .owning_contracts import (
    AdjustedPriceDatasetStore,
    BacktestConfigStore,
    FeatureSchemaStore,
    LabelStore,
)


_FAILURE_REASONS = frozenset({
    "request_invalid", "input_unresolved", "input_tampered", "lineage_mismatch",
    "quality_decision_missing", "quality_decision_rejected", "stage_failed",
    "store_read_failed", "overwrite_conflict", "reproducibility_failed",
    "result_reconciliation_failed",
})
# Stage orders live in uq.contracts.model_layer (single source, shared with
# schema validation and the physical layout validator); aliased here so the
# runner-facing names keep working.
_STAGE_PLAN = RESEARCH_STAGE_ORDER_V1
_STAGE_PLAN_V3 = RESEARCH_STAGE_ORDER_V3
_EXPECTED_STAGE_PLAN_SHA256 = research_stage_plan_sha256()


def stage_plan_for_request(request: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the reviewed stage order for the request contract version.

    V3 through V11 insert ``paper_execution`` before ``result_reconciliation``
    (their normative plans are identical), so both must map to the V3 order:
    the previous ``== 3`` test silently gave V4 the released V1 order, which
    would have numbered the paper stage as ``result_reconciliation`` the moment
    the V4 runtime is enabled. Unknown versions fail closed rather than being
    guessed as V1.
    """
    # V3/V4 runtime execution is refused in runner._validate_plan; the mapping
    # still has to be correct for state numbering, listing and the result path.
    version = request.get("contract_version", 1)
    if version in {1, 2}:
        return tuple(_STAGE_PLAN)
    if version in {3, 4, 5, 6, 7, 8, 9, 10, 11, 12}:
        return tuple(_STAGE_PLAN_V3)
    raise ContractError(f"unsupported research request contract version: {version!r}")
_DEFAULT_STAGE_PLAN = tuple(_STAGE_PLAN)


class ResearchResolutionError(Exception):
    """A typed, fail-closed research request resolution failure."""

    def __init__(self, reason: str, detail: str) -> None:
        if reason not in _FAILURE_REASONS:
            raise ValueError(f"unknown research failure reason: {reason}")
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


class OwningManifestStore(Protocol):
    def read_manifest(self, generation_id: str) -> dict[str, Any]:
        """Return the owning layer's verified manifest for a generation."""


class QualityDecisionProvider(Protocol):
    def resolve(
        self,
        *,
        binding_type: str,
        subject_generation_id: str,
        subject_manifest_digest_sha256: str | None,
        output_family: str,
        provider_config_ref: str,
    ) -> Mapping[str, Any]:
        """Return the owning layer's immutable quality decision."""


@dataclass(frozen=True)
class ResolvedStageBinding:
    stage: str
    output_family: str
    generation_id: str
    manifest_digest_sha256: str
    data_checksum_sha256: str
    physical_path: str | None = None
    quality_decision_checksum_sha256: str | None = None


@dataclass(frozen=True)
class ResolvedExecutionPlan:
    request: dict[str, Any]
    request_manifest_digest_sha256: str
    stage_plan_sha256: str
    stage_bindings: tuple[ResolvedStageBinding, ...]
    resolved_execution_plan_sha256: str


class ResearchChainRequestResolver:
    """Resolve immutable request references through owning-layer stores."""

    def __init__(
        self,
        stores_by_output_family: Mapping[str, Any],
        *,
        membership_store: Any | None = None,
        trading_calendar: Sequence[date] | None = None,
        market_dataset_store: Any | None = None,
        paper_action_root: Path | str | None = None,
        paper_tax_review_path: Path | str | None = None,
        selection_store: Any | None = None,
    ) -> None:
        if (membership_store is None) != (trading_calendar is None):
            raise ContractError(
                "index membership governance requires both a membership store and a trading calendar"
            )
        self.stores_by_output_family = dict(stores_by_output_family)
        self.membership_store = membership_store
        self.trading_calendar = list(trading_calendar) if trading_calendar is not None else None
        self.market_dataset_store = market_dataset_store
        self.paper_action_root = None if paper_action_root is None else Path(paper_action_root)
        self.paper_tax_review_path = (
            None if paper_tax_review_path is None else Path(paper_tax_review_path)
        )
        self.selection_store = selection_store

    def resolve(
        self,
        request: Mapping[str, Any],
        *,
        quality_provider: QualityDecisionProvider | None = None,
        provider_config_ref: str | None = None,
    ) -> ResolvedExecutionPlan:
        try:
            candidate = dict(request)
            request_schema = research_request_schema_name(candidate)
            ModelContractLoader.validate(request_schema, candidate)
            if request_schema in {"research_run_request_v2", "research_run_request_v3", "research_run_request_v4", "research_run_request_v5", "research_run_request_v6", "research_run_request_v7", "research_run_request_v8", "research_run_request_v9", "research_run_request_v10", "research_run_request_v11", "research_run_request_v12"}:
                verify_stage_plan_review(
                    candidate["stage_plan_review"],
                    stage_plan_sha256=candidate["stage_plan_sha256"],
                )
            expected_stage_plan_sha256 = (
                _EXPECTED_STAGE_PLAN_SHA256
                if request_schema == "research_run_request"
                else research_stage_plan_v2_sha256()
                if request_schema == "research_run_request_v2"
                else research_stage_plan_v3_sha256()
                if request_schema == "research_run_request_v3"
                else research_stage_plan_v4_sha256()
                if request_schema == "research_run_request_v4"
                else research_stage_plan_v5_sha256()
                if request_schema == "research_run_request_v5"
                else research_stage_plan_v6_sha256()
            )
            if candidate["stage_plan_sha256"] != expected_stage_plan_sha256:
                raise ResearchResolutionError(
                    "request_invalid",
                    "request stage plan digest does not match the normative v1 plan",
                )
            expected_generation, expected_digest = research_contract_identities(
                candidate, schema_name=request_schema
            )
            if candidate["request_content_generation_id"] != expected_generation:
                raise ResearchResolutionError("request_invalid", "request stable identity mismatch")
            if candidate["manifest_digest_sha256"] != expected_digest:
                raise ResearchResolutionError("request_invalid", "request manifest digest mismatch")
        except ResearchResolutionError:
            raise
        except (ContractError, KeyError, TypeError) as exc:
            raise ResearchResolutionError(
                "request_invalid", f"invalid research request: {exc}"
            ) from exc

        if request_schema in {"research_run_request_v10", "research_run_request_v11", "research_run_request_v12"}:
            if self.selection_store is None:
                raise ResearchResolutionError(
                    "request_invalid", "v10-v12 requires a signed LightGBM selection store"
                )
            try:
                self.selection_store.verify_request_binding(
                    binding=candidate["selection_credential_binding"],
                    template=candidate["model_definition_template"],
                    dataset_policy_template=candidate["dataset_policy_template"],
                    environment=candidate["environment"],
                )
            except ContractError as exc:
                raise ResearchResolutionError(
                    "lineage_mismatch", f"signed LightGBM selection preflight failed: {exc}"
                ) from exc

        binding_specs = (
            ("factor_binding", "factor_partition", "factor_computation", "factor_v1"),
            ("universe_snapshot_binding", "universe_snapshot", "factor_computation", None),
            ("adjusted_price_binding", "adjusted_price_dataset", "dataset_preparation", None),
            ("label_binding", "label_set", "dataset_preparation", "label_set_v1"),
            (
                "feature_preprocessing_binding", "feature_preprocessing",
                "dataset_preparation", "feature_preprocessing_v1",
            ),
            (
                "backtest_config_binding", "backtest_config",
                "backtest_execution", "backtest_config_v1",
            ),
        )
        stage_bindings: list[ResolvedStageBinding] = []
        for request_field, output_family, stage, quality_binding_type in binding_specs:
            store = self.stores_by_output_family.get(output_family)
            if store is None:
                raise ResearchResolutionError(
                    "request_invalid",
                    f"no owning store is registered for output family {output_family}",
                )
            binding = candidate[request_field]
            if binding.get("family") not in {None, output_family}:
                raise ResearchResolutionError(
                    "request_invalid",
                    f"binding family {binding.get('family')} is not supported by output family {output_family}",
                )
            generation_id = binding["generation_id"]
            try:
                manifest = store.read_manifest(generation_id)
            except ContractError as exc:
                detail = str(exc)
                if "tampered" in detail or "identity mismatch" in detail:
                    raise ResearchResolutionError("input_tampered", detail) from exc
                if "malformed" in detail or "ambiguous" in detail:
                    raise ResearchResolutionError("store_read_failed", detail) from exc
                raise ResearchResolutionError("input_unresolved", detail) from exc
            except (OSError, ValueError, TypeError) as exc:
                raise ResearchResolutionError(
                    "store_read_failed", f"owning store read failed: {exc}"
                ) from exc

            if output_family == "feature_preprocessing" and manifest.get("contract_version") == 2:
                exposure_store = self.stores_by_output_family.get("factor_exposure_panel")
                if exposure_store is None:
                    raise ResearchResolutionError(
                        "request_invalid", "no owning store is registered for factor exposure panels"
                    )
                exposure_binding = manifest.get("factor_exposure_binding")
                if not isinstance(exposure_binding, Mapping):
                    raise ResearchResolutionError(
                        "lineage_mismatch", "neutralization manifest has no exposure binding"
                    )
                try:
                    exposure_manifest, _ = exposure_store.read_frame(
                        exposure_binding["generation_id"]
                    )
                except (ContractError, KeyError, TypeError) as exc:
                    raise ResearchResolutionError("input_tampered", str(exc)) from exc
                if (
                    exposure_manifest.get("manifest_digest_sha256")
                    != exposure_binding.get("manifest_digest_sha256")
                    or exposure_manifest.get("data_checksum_sha256")
                    != exposure_binding.get("data_checksum_sha256")
                    or exposure_manifest.get("controls")
                    != manifest.get("policy", {}).get("control_order")
                ):
                    raise ResearchResolutionError(
                        "lineage_mismatch", "neutralization exposure binding does not match its owning panel"
                    )

            # Not every owning family publishes a manifest digest. ``universe_snapshot.v1``
            # carries none -- its identity IS the content hash (re-derived from the
            # document by the store on read) -- yet every research request schema
            # requires a 64-hex ``manifest_digest_sha256`` on the binding. Comparing
            # strictly would make a universe binding impossible to satisfy: only
            # ``None`` would pass, and the schema forbids null. Compare only when the
            # manifest actually publishes a digest, and otherwise treat the
            # generation id as the identity, which is what the store already
            # verifies.
            requested_digest = binding.get("manifest_digest_sha256")
            published_digest = manifest.get("manifest_digest_sha256")
            if requested_digest is not None:
                expected_digest = published_digest if published_digest is not None else generation_id
                if expected_digest != requested_digest:
                    raise ResearchResolutionError(
                        "input_tampered",
                        f"manifest digest mismatch for {output_family} generation {generation_id}",
                    )
            data_checksum = _data_checksum_for(output_family, manifest)
            if data_checksum is None:
                raise ResearchResolutionError(
                    "lineage_mismatch",
                    f"owning manifest has no data checksum: {output_family}",
                )
            resolved_quality_binding_type = quality_binding_type
            if output_family == "feature_preprocessing":
                resolved_quality_binding_type = (
                    "feature_preprocessing_v2"
                    if manifest.get("contract_version") == 2
                    else "feature_preprocessing_v1"
                )
            if resolved_quality_binding_type is not None:
                _resolve_quality_decision(
                    quality_provider=quality_provider,
                    provider_config_ref=provider_config_ref,
                    binding_type=resolved_quality_binding_type,
                    subject_generation_id=generation_id,
                    # The content digest a review commits to is the *generation id*,
                    # not the manifest digest. Generation ids are content hashes by
                    # construction, and this is what every stage re-verifies against
                    # (adapters.py passes generation_id). Forwarding the manifest
                    # digest here made the two unverifiable against each other for any
                    # family where digest != generation.
                    subject_manifest_digest_sha256=(
                        None if resolved_quality_binding_type == "factor_v1" else generation_id
                    ),
                    output_family=output_family,
                )
            stage_bindings.append(ResolvedStageBinding(
                stage=stage,
                output_family=output_family,
                generation_id=generation_id,
                manifest_digest_sha256=manifest.get("manifest_digest_sha256", generation_id),
                data_checksum_sha256=data_checksum,
                quality_decision_checksum_sha256=manifest.get(
                    "quality_report_checksum_sha256"
                ),
            ))

        if request_schema in {"research_run_request_v6", "research_run_request_v7", "research_run_request_v8", "research_run_request_v9", "research_run_request_v10", "research_run_request_v11", "research_run_request_v12"}:
            sample_binding = candidate["sample_construction_binding"]
            if sample_binding.get("family") not in {None, "sample_construction"}:
                raise ResearchResolutionError(
                    "request_invalid",
                    f"binding family {sample_binding.get('family')} is not supported by "
                    "output family sample_construction",
                )
            store = self.stores_by_output_family.get("sample_construction")
            if store is None:
                raise ResearchResolutionError(
                    "request_invalid",
                    "no owning store is registered for output family sample_construction",
                )
            try:
                manifest = store.read_manifest(sample_binding["generation_id"])
            except ContractError as exc:
                detail = str(exc)
                if "tampered" in detail or "identity mismatch" in detail:
                    raise ResearchResolutionError("input_tampered", detail) from exc
                if "malformed" in detail or "ambiguous" in detail:
                    raise ResearchResolutionError("store_read_failed", detail) from exc
                raise ResearchResolutionError("input_unresolved", detail) from exc
            if manifest.get("manifest_digest_sha256") != sample_binding.get("manifest_digest_sha256"):
                raise ResearchResolutionError(
                    "input_tampered", "sample construction manifest digest mismatch"
                )
            _resolve_quality_decision(
                quality_provider=quality_provider,
                provider_config_ref=provider_config_ref,
                binding_type="sample_construction_v1",
                subject_generation_id=sample_binding["generation_id"],
                subject_manifest_digest_sha256=sample_binding["generation_id"],
                output_family="sample_construction",
            )
            stage_bindings.append(ResolvedStageBinding(
                stage="dataset_preparation",
                output_family="sample_construction",
                generation_id=manifest["generation_id"],
                manifest_digest_sha256=manifest["manifest_digest_sha256"],
                data_checksum_sha256=manifest["data_checksum_sha256"],
                physical_path=(
                    f"sample_construction/generation={manifest['generation_id']}/manifest.json"
                ),
                quality_decision_checksum_sha256=manifest.get(
                    "quality_report_checksum_sha256"
                ),
            ))

        self._verify_contract_version_inputs(request_schema, candidate)
        if request_schema in {"research_run_request_v8", "research_run_request_v9", "research_run_request_v10", "research_run_request_v11", "research_run_request_v12"}:
            self._verify_v8_risk_returns(candidate)
            self._verify_v8_industry_binding(candidate)

        execution_plan = {
            "schema_version": "v1",
            "request_content_generation_id": candidate["request_content_generation_id"],
            "stage_plan_sha256": candidate["stage_plan_sha256"],
            "stage_bindings": [
                {
                    "stage": binding.stage,
                    "output_family": binding.output_family,
                    "generation_id": binding.generation_id,
                    "manifest_digest_sha256": binding.manifest_digest_sha256,
                    "data_checksum_sha256": binding.data_checksum_sha256,
                }
                for binding in stage_bindings
            ],
        }
        return ResolvedExecutionPlan(
            request=candidate,
            request_manifest_digest_sha256=candidate["manifest_digest_sha256"],
            stage_plan_sha256=candidate["stage_plan_sha256"],
            stage_bindings=tuple(stage_bindings),
            resolved_execution_plan_sha256=sha256_json(execution_plan),
        )

    def _verify_contract_version_inputs(
        self, request_schema: str, candidate: dict[str, Any]
    ) -> None:
        """Verify the extra input sets a contract version declares.

        v5 is v4 plus the paper-execution template, so it carries the same required
        `index_membership_binding` / `factor_partition_set_binding` and must bind them
        to their owning stores exactly as v4 does; a v5 run must not skip the PIT
        membership check merely because its paper bindings resolve first.
        """
        if request_schema in {"research_run_request_v4", "research_run_request_v5", "research_run_request_v6", "research_run_request_v7", "research_run_request_v8", "research_run_request_v9", "research_run_request_v10", "research_run_request_v11", "research_run_request_v12"}:
            self._verify_v4_input_sets(candidate)
        if request_schema in {"research_run_request_v5", "research_run_request_v6", "research_run_request_v7", "research_run_request_v8", "research_run_request_v9", "research_run_request_v10", "research_run_request_v11", "research_run_request_v12"}:
            if request_schema in {"research_run_request_v9", "research_run_request_v10", "research_run_request_v11", "research_run_request_v12"}:
                self._verify_v9_paper_bindings(candidate)
            else:
                self._verify_v5_paper_bindings(candidate)

    def _verify_v8_risk_returns(self, candidate: dict[str, Any]) -> None:
        """Resolve v3 portfolio risk returns and require prior-window coverage."""
        template = candidate["portfolio_definition_template"]
        if template.get("weight_scheme") != "risk_parity":
            if template.get("risk_model_binding") is not None:
                raise ResearchResolutionError(
                    "lineage_mismatch", "non-risk-parity portfolio must not bind risk returns"
                )
            return
        binding = template.get("risk_model_binding")
        if not isinstance(binding, dict) or binding.get("family") != "portfolio_risk_returns_v1":
            raise ResearchResolutionError(
                "input_unresolved", "risk-parity portfolio requires a governed risk-returns binding"
            )
        store = self.stores_by_output_family.get("portfolio_risk_returns")
        if store is None:
            raise ResearchResolutionError(
                "request_invalid", "no owning store is registered for portfolio_risk_returns"
            )
        try:
            manifest, _ = store.read(binding["generation_id"])
        except ContractError as exc:
            detail = str(exc)
            reason = "input_tampered" if ("tampered" in detail or "identity mismatch" in detail) else "input_unresolved"
            raise ResearchResolutionError(reason, detail) from exc
        if manifest.get("manifest_digest_sha256") != binding.get("manifest_digest_sha256"):
            raise ResearchResolutionError(
                "input_tampered", "portfolio risk-returns manifest digest mismatch"
            )
        sessions = manifest.get("calendar_sessions", [])
        lookback = template.get("scheme_parameters", {}).get("lookback_sessions")
        start = candidate["window_start_date"]
        end = candidate["window_end_date"]
        before_start = [session for session in sessions if session < start]
        within_window = [session for session in sessions if start <= session <= end]
        if len(before_start) < lookback or not within_window or sessions[-1] < end:
            raise ResearchResolutionError(
                "input_unresolved",
                "portfolio risk returns calendar lacks the full prior lookback and research window",
            )
        if (manifest.get("observation_visibility") != "available_after_session_close"
                or manifest.get("strict_prior_session_policy") is not True):
            raise ResearchResolutionError(
                "lineage_mismatch", "portfolio risk returns do not enforce prior-session visibility"
            )

    def _verify_v8_industry_binding(self, candidate: dict[str, Any]) -> None:
        """Bind industry caps/neutral weights to the backtest's PIT execution facts."""
        template = candidate["portfolio_definition_template"]
        constraints = template.get("constraints", {})
        industry_cap = constraints.get("max_industry_weight")
        required = template.get("weight_scheme") == "industry_neutral" or (
            industry_cap is not None and industry_cap < 1.0
        )
        binding = template.get("industry_source_binding")
        if binding is None:
            if required:
                raise ResearchResolutionError(
                    "input_unresolved", "industry-aware portfolio requires a point-in-time industry binding"
                )
            return
        if (binding.get("source_type") != "governed_execution_facts"
                or binding.get("industry_column") != "industry"):
            raise ResearchResolutionError(
                "lineage_mismatch", "portfolio industry binding must use the governed industry facts column"
            )
        config_store = self.stores_by_output_family.get("backtest_config")
        if config_store is None:
            raise ResearchResolutionError(
                "request_invalid", "industry-aware portfolio has no backtest config store"
            )
        config_binding = candidate["backtest_config_binding"]
        try:
            config_manifest = config_store.read_manifest(config_binding["generation_id"])
        except ContractError as exc:
            raise ResearchResolutionError("input_unresolved", str(exc)) from exc
        facts_binding = config_manifest.get("execution_facts_binding")
        if (not isinstance(facts_binding, dict)
                or facts_binding.get("generation_id") != binding.get("manifest_generation_id")):
            raise ResearchResolutionError(
                "lineage_mismatch", "portfolio industry facts differ from the reviewed backtest config"
            )
        try:
            from ..backtest.execution_facts import ExecutionFactsStore, facts_binding as facts_manifest_binding

            facts_manifest, facts_frame = ExecutionFactsStore(config_store.root).read(
                facts_binding["generation_id"]
            )
        except ContractError as exc:
            reason = "input_tampered" if ("tampered" in str(exc) or "identity mismatch" in str(exc)) else "input_unresolved"
            raise ResearchResolutionError(reason, str(exc)) from exc
        if facts_manifest_binding(facts_manifest) != facts_binding:
            raise ResearchResolutionError(
                "input_tampered", "execution-facts manifest binding mismatch"
            )
        if (facts_manifest["window_start"] > candidate["window_start_date"]
                or facts_manifest["window_end"] < candidate["window_end_date"]):
            raise ResearchResolutionError(
                "input_unresolved", "execution facts do not cover the portfolio research window"
            )
        window_facts = facts_frame.loc[
            facts_frame["date"].between(candidate["window_start_date"], candidate["window_end_date"])
        ]
        if window_facts.empty or window_facts["industry"].notna().sum() == 0:
            raise ResearchResolutionError(
                "input_unresolved", "execution facts have no point-in-time industry labels in the request window"
            )

    def _verify_v5_paper_bindings(self, candidate: dict[str, Any]) -> None:
        """Resolve template-v2 paper bindings against the published market-data store.

        Each template field names exactly one governed publisher family (the
        template schema pins the family per field; the comparison here is the
        resolver-level lock for callers that bypass schema validation), and the
        bound window must cover the research window: a binding that pins last
        year's partitions while the request runs this year's window is a
        lineage break, not an input the store merely failed to publish.
        """
        template = candidate.get("paper_execution_template", {})
        if not self.market_dataset_store:
            raise ResearchResolutionError(
                "request_invalid",
                "v5-v8 request requires a market_dataset_store for paper input resolution",
            )
        _PAPER_BINDING_FAMILIES = {
            "market_data_binding": "bars_daily_v2",
            "calendar_binding": "trading_calendar_snapshot_v1",
            "suspension_binding": "suspension_snapshot_v1",
            "corporate_action_binding": "dividend_event_v1",
        }
        # The schema pins only the shape of these dates (^\d{4}-\d{2}-\d{2}$),
        # not the calendar: a shape-valid non-date like "2026-99-99" passes
        # validation, and a bare ValueError here would surface at the CLI as an
        # untyped configuration_failure instead of the resolution failure it is.
        try:
            window_start = date.fromisoformat(candidate["window_start_date"])
            window_end = date.fromisoformat(candidate["window_end_date"])
        except ValueError as exc:
            raise ResearchResolutionError(
                "request_invalid",
                f"request window date is not a real calendar date: {exc}",
            ) from exc
        for field, expected_family in _PAPER_BINDING_FAMILIES.items():
            binding = template.get(field)
            if not binding:
                raise ResearchResolutionError("input_unresolved", f"missing paper binding: {field}")
            if binding.get("family") != expected_family:
                raise ResearchResolutionError(
                    "lineage_mismatch",
                    f"paper binding {field} must name family {expected_family}, "
                    f"got {binding.get('family')!r}",
                )
            try:
                binding_start = date.fromisoformat(binding["window_start"])
                binding_end = date.fromisoformat(binding["window_end"])
            except ValueError as exc:
                raise ResearchResolutionError(
                    "input_unresolved",
                    f"paper binding {field} window date is not a real calendar date: {exc}",
                ) from exc
            if binding_start > window_start or binding_end < window_end:
                raise ResearchResolutionError(
                    "input_unresolved",
                    f"paper binding {field} window "
                    f"[{binding['window_start']}, {binding['window_end']}] does not cover "
                    f"the research window [{candidate['window_start_date']}, {candidate['window_end_date']}]",
                )
            try:
                self.market_dataset_store.verify_set_binding(binding)
            except ResearchResolutionError:
                raise
            except ContractError as exc:
                detail = str(exc)
                if "tampered" in detail or "mismatch" in detail:
                    raise ResearchResolutionError("input_tampered", detail) from exc
                raise ResearchResolutionError("input_unresolved", detail) from exc

    def _verify_v9_paper_bindings(
        self, candidate: dict[str, Any], *, expected_sessions: Sequence[str] | None = None,
    ) -> None:
        """Read every paper-window v4 input before any research stage runs."""
        if self.market_dataset_store is None or self.paper_action_root is None:
            raise ResearchResolutionError(
                "request_invalid", "v9 paper input resolution requires market and action stores"
            )
        template = candidate["paper_execution_template"]
        try:
            start = date.fromisoformat(template["paper_window_start_date"])
            end = date.fromisoformat(template["paper_window_end_date"])
            request_start = date.fromisoformat(candidate["window_start_date"])
            request_end = date.fromisoformat(candidate["window_end_date"])
        except (TypeError, ValueError) as exc:
            raise ResearchResolutionError("request_invalid", "invalid v9 paper window date") from exc
        if not (request_start <= start < end <= request_end):
            raise ResearchResolutionError(
                "request_invalid", "v9 paper window must lie inside the research window"
            )
        for field, family in (
            ("market_data_binding", "bars_daily_v2"),
            ("calendar_binding", "trading_calendar_snapshot_v1"),
            ("suspension_binding", "suspension_snapshot_v1"),
        ):
            binding = template[field]
            if (binding.get("family") != family
                    or binding.get("window_start") != start.isoformat()
                    or binding.get("window_end") != end.isoformat()):
                raise ResearchResolutionError(
                    "lineage_mismatch", f"v9 paper {field} differs from the paper window"
                )
            try:
                self.market_dataset_store.verify_set_binding(binding)
            except ContractError as exc:
                reason = "input_tampered" if "tampered" in str(exc) or "mismatch" in str(exc) else "input_unresolved"
                raise ResearchResolutionError(reason, str(exc)) from exc
        from ..execution.market_source import PublishedPaperV4MarketData, PublishedPaperV5MarketData

        action = template["corporate_action_binding"]
        calendar = template["action_calendar_binding"]
        try:
            tax_bound_paper = candidate['contract_version'] in {11, 12}
            source_type = (
                PublishedPaperV5MarketData
                if tax_bound_paper else PublishedPaperV4MarketData
            )
            if tax_bound_paper and self.paper_tax_review_path is None:
                raise ResearchResolutionError(
                    'request_invalid', 'v11/v12 requires an issuer tax review document'
                )
            source = source_type(
                self.market_dataset_store, window_start=start, window_end=end,
                action_root=self.paper_action_root,
                action_generation_id=action["dataset_generation_id"],
                action_checksum_sha256=action["data_checksum_sha256"],
                action_calendar_generation_id=calendar["dataset_generation_id"],
                action_calendar_checksum_sha256=calendar["data_checksum_sha256"],
                execution_facts_binding=template["execution_facts_binding"],
                **({'tax_review_path': self.paper_tax_review_path}
                   if tax_bound_paper else {}),
            )
        except ContractError as exc:
            reason = "input_tampered" if "checksum" in str(exc) or "mismatch" in str(exc) else "input_unresolved"
            raise ResearchResolutionError(reason, str(exc)) from exc
        sessions = [day.isoformat() for day in source.sessions()]
        if len(sessions) < 2:
            raise ResearchResolutionError("input_unresolved", "v9 paper window has no execution session")
        test_splits = [
            split for split in candidate["dataset_policy_template"]["split_policy"]["splits"]
            if split["name"] == "test"
        ]
        if len(test_splits) != 1:
            raise ResearchResolutionError("request_invalid", "v9 paper request requires exactly one test split")
        test = test_splits[0]
        if (sessions[0] != test["start_date"]
                or sessions[-2] != test["end_date"]
                or sessions[-1] <= sessions[-2]):
            raise ResearchResolutionError(
                "lineage_mismatch",
                "v9 paper decisions must cover the governed test sessions and end with the next execution session",
            )
        if expected_sessions is not None and sessions != list(expected_sessions):
            raise ResearchResolutionError(
                "lineage_mismatch", "v9 paper sessions differ from the governed test and execution dates",
            )
        actual = source.bindings()
        for field, family in (
            ("market_data_binding", "bars_daily_v2"),
            ("calendar_binding", "trading_calendar_snapshot_v1"),
            ("suspension_binding", "suspension_snapshot_v1"),
        ):
            if template[field] != actual[family]:
                raise ResearchResolutionError("input_tampered", f"v9 paper {field} identity mismatch")
        if candidate['contract_version'] in {11, 12}:
            if template['dividend_tax_review_binding'] != source.v5_tax_review_binding():
                raise ResearchResolutionError(
                    'lineage_mismatch', 'v11/v12 issuer review differs from paper template'
                )
            store = self.stores_by_output_family.get('backtest_config')
            if store is None:
                raise ResearchResolutionError(
                    'request_invalid', 'v11/v12 requires a backtest config store'
                )
            try:
                config = store.read_manifest(
                    candidate['backtest_config_binding']['generation_id']
                )
            except ContractError as exc:
                raise ResearchResolutionError('input_unresolved', str(exc)) from exc
            if (config['contract_version'] != 5
                    or config['manifest_digest_sha256']
                    != candidate['backtest_config_binding']['manifest_digest_sha256']
                    or (config['start_date'], config['end_date'])
                    != (start.isoformat(), end.isoformat())
                    or config['price_source_binding'] != template['market_data_binding']
                    or config['corporate_action_binding']
                    != template['corporate_action_binding']
                    or config['calendar_binding'] != {
                        'generation_id': template['action_calendar_binding']['dataset_generation_id'],
                        'checksum_sha256': template['action_calendar_binding']['data_checksum_sha256'],
                    }
                    or config['dividend_tax_review_binding']
                    != template['dividend_tax_review_binding']
                    or config['dividend_tax_account_model']
                    != template['dividend_tax_account_model']
                    or config['execution_facts_binding']
                    != template['execution_facts_binding']):
                raise ResearchResolutionError(
                    'lineage_mismatch', 'v11/v12 paper market, action, tax or facts differ from v5 backtest'
                )


    def _verify_v4_input_sets(self, request: dict[str, Any]) -> None:
        """Bind a v4-v11 request to the PIT membership and factor partition sets."""
        if self.membership_store is None or self.trading_calendar is None:
            raise ResearchResolutionError(
                "request_invalid",
                "v4-v11 requests require an index membership store and a governed trading calendar",
            )
        factor_store = self.stores_by_output_family.get("factor_partition")
        if factor_store is None:
            raise ResearchResolutionError(
                "request_invalid",
                "no owning store is registered for output family factor_partition",
            )
        try:
            verify_request_input_sets(
                request,
                membership_store=self.membership_store,
                factor_store=factor_store,
                trading_days=self.trading_calendar,
            )
        except ContractError as exc:
            detail = str(exc)
            code = (
                "input_tampered"
                if "tampered" in detail or "digest mismatch" in detail
                else "input_unresolved"
            )
            raise ResearchResolutionError(code, detail) from exc


class FileResearchRunStore:
    """Atomic, immutable Research Run ledger for request and dry-run states."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def publish_request(self, manifest: Mapping[str, Any], *, path_policy: str) -> PublishedRequest:
        if path_policy != "strict_v1":
            raise ContractError("unsupported research path policy")
        request = dict(manifest)
        request_schema = research_request_schema_name(request)
        ModelContractLoader.validate(request_schema, request)
        expected_generation, expected_digest = research_contract_identities(
            request, schema_name=request_schema
        )
        if request["request_content_generation_id"] != expected_generation:
            raise ContractError("research request stable content identity mismatch")
        if request["manifest_digest_sha256"] != expected_digest:
            raise ContractError("research request manifest digest mismatch")
        request_generation = request["request_content_generation_id"]
        relative_path = _request_relative_path(request_generation, request["run_id"])
        path = self._atomic_write(relative_path, request)
        return PublishedRequest(
            manifest_path=path,
            manifest_digest_sha256=request["manifest_digest_sha256"],
        )

    def read_request(
        self,
        request_content_generation_id: str,
        manifest_digest_sha256: str,
        run_id: str,
    ) -> Mapping[str, Any]:
        base = self.root / "research_runs" / "requests"
        request_path = (
            base / f"request={request_content_generation_id}" / f"run={run_id}" / "manifest.json"
        )
        if not request_path.is_file():
            raise ContractError(
                f"unpublished research request: {request_content_generation_id} run={run_id}"
            )
        request = _read_json(request_path)
        request_schema = research_request_schema_name(request)
        ModelContractLoader.validate(request_schema, request)
        expected_generation, expected_digest = research_contract_identities(
            request, schema_name=request_schema
        )
        if request["request_content_generation_id"] != request_content_generation_id:
            raise ContractError("research request generation mismatch")
        if request["request_content_generation_id"] != expected_generation:
            raise ContractError("research request stable content identity mismatch")
        if request["run_id"] != run_id:
            raise ContractError("research request run id mismatch")
        if request["manifest_digest_sha256"] != manifest_digest_sha256:
            raise ContractError("research request manifest digest mismatch")
        if request["manifest_digest_sha256"] != expected_digest:
            raise ContractError("research request manifest digest mismatch")
        if request["manifest_digest_sha256"] != manifest_digest_sha256:
            raise ContractError("research request manifest digest mismatch")
        return request

    def publish_state(self, manifest: Mapping[str, Any], *, stage: str) -> PublishedState:
        state = dict(manifest)
        ModelContractLoader.validate("research_run_state", state)
        stage_record = state["stage_records"][-1]
        if stage_record["stage"] != stage:
            raise ContractError("state stage does not match publication stage")
        stage_number = stage_plan_for_request(state).index(stage)
        relative_path = Path("research_runs") / "states" / f"request={state['request_content_generation_id']}" / f"run={state['run_id']}" / f"stage={stage_number:02d}" / "manifest.json"
        existing = self.root / relative_path
        if existing.exists() and not existing.is_symlink():
            # A retried run rewrites its own stage ledger. Unlike the request or the
            # governed artifacts, this document is a *status* record rather than an
            # immutable input, and a run whose stage failed is expected to publish
            # that stage again with a later outcome. Only two outcomes are possible
            # here, because `relative_path` is derived from this document's own
            # request and run ids: a document can never address another run's ledger,
            # so comparing ids would be an unreachable branch. Either the content is
            # byte-identical, in which case the recorded outcome already stands and
            # the file is left untouched, or it is a fresh outcome for the same stage
            # and replaces it.
            previous = _read_json(existing)
            if previous.get("manifest_digest_sha256") != state["manifest_digest_sha256"]:
                staging = existing.parent / f".{existing.name}.staging.{uuid.uuid4().hex}"
                staging.write_text(
                    json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8"
                )
                os.replace(staging, existing)
                descriptor = os.open(existing.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            path = existing
        else:
            path = self._atomic_write(relative_path, state)
        return PublishedState(
            manifest_path=path,
            manifest_digest_sha256=state["manifest_digest_sha256"],
        )

    def read_published_document(
        self,
        output_family: str,
        generation_id: str,
        *,
        manifest_digest_sha256: str,
        data_checksum_sha256: str,
    ) -> dict[str, Any]:
        """Read an owning manifest by its Research Chain output family."""
        import json as _json

        family_roots = {
            "factor_partition": self.root / "factors",
            "label_set": self.root / "label_sets",
        }
        base = family_roots.get(output_family)
        if base is None:
            raise ContractError(f"unsupported published document family: {output_family}")
        matches: list[Path] = []
        if base.exists():
            for path in base.rglob("manifest.json"):
                try:
                    manifest = _json.loads(path.read_text(encoding="utf-8"))
                except (OSError, _json.JSONDecodeError):
                    continue
                if manifest.get("generation_id") == generation_id:
                    matches.append(manifest)
        if not matches:
            raise ContractError(f"unpublished {output_family}: {generation_id}")
        if len(matches) != 1:
            raise ContractError(f"ambiguous {output_family}: {generation_id}")
        manifest = matches[0]
        if manifest.get("manifest_digest_sha256") != manifest_digest_sha256:
            raise ContractError(f"{output_family} manifest digest mismatch")
        if manifest.get("data_checksum_sha256") != data_checksum_sha256:
            raise ContractError(f"{output_family} data checksum mismatch")
        return manifest

    def read_state(
        self,
        request_content_generation_id: str,
        run_id: str,
        stage: str,
        manifest_digest_sha256: str,
    ) -> Mapping[str, Any]:
        # Locate the snapshot by its own stage record rather than by the module
        # default stage number: V3/V4/V5 number paper_execution at 08 while the
        # default V1 order has no such stage, so a hardcoded lookup could never
        # read a published paper_execution state back.
        base = (
            self.root / "research_runs" / "states"
            / f"request={request_content_generation_id}" / f"run={run_id}"
        )
        if not base.exists():
            raise ContractError(f"research state is unavailable: {stage}")
        matches: list[Mapping[str, Any]] = []
        for manifest_path in sorted(base.glob("stage=*/manifest.json")):
            candidate = _read_json(manifest_path)
            ModelContractLoader.validate("research_run_state", candidate)
            if candidate["stage_records"][-1]["stage"] == stage:
                matches.append(candidate)
        if len(matches) != 1:
            raise ContractError(f"research state for stage {stage} is missing or ambiguous")
        state = matches[0]
        if state["manifest_digest_sha256"] != manifest_digest_sha256:
            raise ContractError("research state manifest digest mismatch")
        return state

    def list_state_snapshots(
        self, request_content_generation_id: str, run_id: str
    ) -> list[StateSummary]:
        base = (
            self.root / "research_runs" / "states"
            / f"request={request_content_generation_id}" / f"run={run_id}"
        )
        if not base.exists():
            return []
        summaries: list[StateSummary] = []
        for manifest_path in base.glob("stage=*/manifest.json"):
            state = _read_json(manifest_path)
            ModelContractLoader.validate("research_run_state", state)
            stage_record = state["stage_records"][-1]
            summaries.append(StateSummary(
                stage=stage_record["stage"],
                manifest_digest_sha256=state["manifest_digest_sha256"],
                status=state["final_status"],
            ))
        if not summaries:
            return []
        # The states of a run share the request's contract version — derive
        # the listing order from the documents themselves (any of them); a
        # hardcoded V1 order would silently drop V3 paper_execution
        # snapshots, which publish_state now numbers correctly.
        order = stage_plan_for_request(state)
        summaries_by_stage = {item.stage: item for item in summaries}
        return [summaries_by_stage[stage] for stage in order if stage in summaries_by_stage]

    def publish_result(self, manifest: Mapping[str, Any], *, path_policy: str) -> PublishedResult:
        if path_policy != "strict_v1":
            raise ContractError("unsupported research path policy")
        result = dict(manifest)
        ModelContractLoader.validate("research_run_result", result)
        expected_generation, expected_digest = research_contract_identities(
            result, schema_name="research_run_result"
        )
        if result["result_content_generation_id"] != expected_generation:
            raise ContractError("research result stable content identity mismatch")
        if result["manifest_digest_sha256"] != expected_digest:
            raise ContractError("research result manifest digest mismatch")
        relative_path = _result_relative_path(
            result["request_content_generation_id"],
            result["run_id"],
            result["result_content_generation_id"],
        )
        path = self._atomic_write(relative_path, result)
        return PublishedResult(
            manifest_path=path,
            manifest_digest_sha256=result["manifest_digest_sha256"],
        )

    def read_result(self, result_generation_id: str, manifest_digest_sha256: str) -> Mapping[str, Any]:
        base = self.root / "research_runs" / "results"
        matches = [
            path.parent
            for path in base.glob(f"request=*/run=*/result={result_generation_id}/manifest.json")
            if base.exists()
        ]
        if not matches:
            raise ContractError(f"unpublished research result: {result_generation_id}")
        if len(matches) > 1:
            raise ContractError(f"ambiguous research result: {result_generation_id}")
        result = _read_json(matches[0] / "manifest.json")
        ModelContractLoader.validate("research_run_result", result)
        expected_generation, expected_digest = research_contract_identities(
            result, schema_name="research_run_result"
        )
        if result["result_content_generation_id"] != result_generation_id:
            raise ContractError("research result generation mismatch")
        if result["result_content_generation_id"] != expected_generation:
            raise ContractError("research result stable content identity mismatch")
        if result["manifest_digest_sha256"] != manifest_digest_sha256:
            raise ContractError("research result manifest digest mismatch")
        if result["manifest_digest_sha256"] != expected_digest:
            raise ContractError("research result manifest digest mismatch")
        result_binding = result["stage_records"][-1]["output_bindings"][-1]
        if result_binding["output_family"] != "research_run_result":
            raise ContractError("research result reconciliation binding is missing")
        if result_binding["generation_id"] != result_generation_id:
            raise ContractError("research result reconciliation generation mismatch")
        if result_binding["manifest_digest_sha256"] != manifest_digest_sha256:
            raise ContractError("research result reconciliation digest mismatch")
        runtime_stage_records = result["stage_records"][1:-1]
        # The expected runtime stages are the request's own plan. This used to
        # hardcode V1 "because the V3 paper-execution runtime is disabled", but
        # v5 has been executable since then: a v5/v6 result legitimately carries
        # `paper_execution`, so the V1 list could never match and *every* v5/v6
        # result failed this closure check on read. `stage_plan_for_request`
        # refuses an unsupported version, so deriving from the payload does not
        # loosen the check — the version still selects exactly one legal order.
        expected_runtime_stages = list(stage_plan_for_request(result))[1:-1]
        if [record.get("stage") for record in runtime_stage_records] != expected_runtime_stages:
            raise ContractError("research result stage closure is incomplete")
        if any(record.get("status") != "passed" for record in runtime_stage_records):
            raise ContractError("research result contains failed stages")
        for record in runtime_stage_records:
            bindings = record.get("output_bindings")
            if not isinstance(bindings, list) or not bindings:
                raise ContractError(f"research result stage output is missing: {record['stage']}")
            for binding in bindings:
                family = binding.get("output_family")
                if result["readback_status"].get(family) != "passed":
                    raise ContractError(f"research result has no passed readback evidence: {family}")
        return result

    def _atomic_write(self, relative_path: Path, document: Mapping[str, Any]) -> Path:
        absolute_path = self.root / relative_path
        if absolute_path.parent.exists() and absolute_path.parent.is_symlink():
            raise ContractError("research ledger parent is symlinked")
        if absolute_path.exists() or absolute_path.is_symlink():
            raise ContractError(f"immutable research manifest already exists: {relative_path}")
        stage = document.get("stage_records", [{}])[-1].get("stage") if "stage_records" in document else None
        kind = (
            "request" if relative_path.parts[1] == "requests"
            else "result" if relative_path.parts[1] == "results"
            else "state"
        )
        validate_research_layout(
            absolute_path,
            data_root=self.root,
            kind=kind,
            request_generation_id=document["request_content_generation_id"],
            run_id=document["run_id"],
            stage=stage,
            result_generation_id=document.get("result_content_generation_id"),
            require_parent=False,
            # The document carries its contract version, so its own stage
            # plan — not a validator default — decides the stage number.
            stage_order=stage_plan_for_request(document) if kind == "state" else None,
        )
        absolute_path.parent.mkdir(parents=True, exist_ok=False)
        staging = absolute_path.parent / f".{absolute_path.name}.staging.{uuid.uuid4().hex}"
        try:
            staging.write_text(json.dumps(document, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            os.replace(staging, absolute_path)
            descriptor = os.open(absolute_path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return absolute_path


def build_dry_run_state(
    plan: ResolvedExecutionPlan,
    *,
    runner_identity: Mapping[str, str],
    created_at: str | None = None,
) -> dict[str, Any]:
    request = plan.request
    state: dict[str, Any] = {
        "contract_version": request.get("contract_version", 1),
        "schema_version": "1.0.0",
        "request_content_generation_id": request["request_content_generation_id"],
        "request_manifest_digest_sha256": plan.request_manifest_digest_sha256,
        "run_id": request["run_id"],
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
        "runner_identity": dict(runner_identity),
        "intent": "dry_run",
        "stage_records": [{
            "stage": "resolve_request",
            "status": "passed",
            "output_bindings": [{
                "output_family": "research_run_request",
                "generation_id": request["request_content_generation_id"],
                "manifest_digest_sha256": plan.request_manifest_digest_sha256,
                "data_checksum_sha256": sha256_json(request),
                "physical_path": str(_request_relative_path(
                    request["request_content_generation_id"], request["run_id"]
                )),
                "quality_decision_checksum_sha256": "0" * 64,
                "failure_reason": None,
            }],
            "failure_reason": None,
        }],
        "final_status": "passed",
    }
    state["state_content_generation_id"] = "0" * 64
    state["manifest_digest_sha256"] = "0" * 64
    generation, digest = research_contract_identities(state, schema_name="research_run_state")
    state["state_content_generation_id"] = generation
    state["manifest_digest_sha256"] = digest
    ModelContractLoader.validate("research_run_state", state)
    return state


def _resolve_quality_decision(
    *,
    quality_provider: QualityDecisionProvider | None,
    provider_config_ref: str | None,
    binding_type: str,
    subject_generation_id: str,
    subject_manifest_digest_sha256: str | None,
    output_family: str,
) -> None:
    if quality_provider is None:
        raise ResearchResolutionError(
            "quality_decision_missing",
            f"quality provider is not configured for {output_family}",
        )
    if provider_config_ref is None:
        raise ResearchResolutionError(
            "quality_decision_missing",
            f"provider configuration is missing for {output_family}",
        )
    try:
        decision = quality_provider.resolve(
            binding_type=binding_type,
            subject_generation_id=subject_generation_id,
            subject_manifest_digest_sha256=subject_manifest_digest_sha256,
            output_family=output_family,
            provider_config_ref=provider_config_ref,
        )
    except ResearchResolutionError as exc:
        if exc.reason in {"quality_decision_missing", "quality_decision_rejected"}:
            raise
        raise ResearchResolutionError("quality_decision_missing", exc.detail) from exc
    except ContractError as exc:
        detail = str(exc)
        if "unregistered" in detail or "untrusted" in detail or "trust anchor" in detail:
            raise ResearchResolutionError("quality_decision_rejected", detail) from exc
        raise ResearchResolutionError("quality_decision_missing", detail) from exc
    except (OSError, ValueError, TypeError) as exc:
        raise ResearchResolutionError(
            "quality_decision_missing", f"quality provider failed: {exc}"
        ) from exc

    try:
        candidate = dict(decision)
        ModelContractLoader.validate("quality_decision", candidate)
        if candidate["binding_type"] != binding_type:
            raise ContractError("quality decision binding mismatch")
        if candidate["subject_generation_id"] != subject_generation_id:
            raise ContractError("quality decision subject generation mismatch")
        if candidate.get("subject_manifest_digest_sha256") != subject_manifest_digest_sha256:
            raise ContractError("quality decision subject digest mismatch")
    except ContractError as exc:
        detail = str(exc)
        if "trust anchor" in detail:
            raise ResearchResolutionError("quality_decision_rejected", detail) from exc
        raise ResearchResolutionError("quality_decision_missing", detail) from exc


def _data_checksum_for(output_family: str, manifest: Mapping[str, Any]) -> str | None:
    if output_family == "factor_partition":
        return manifest.get("data_checksum_sha256")
    if output_family == "universe_snapshot":
        return manifest.get("members_artifact", {}).get("checksum_sha256")
    if output_family == "adjusted_price_dataset":
        return manifest.get("data_checksum_sha256")
    if output_family == "label_set":
        return manifest.get("data_checksum_sha256")
    if output_family == "feature_preprocessing":
        return manifest.get("output_frame_sha256")
    if output_family == "sample_construction":
        return manifest.get("data_checksum_sha256")
    if output_family == "backtest_config":
        binding = manifest.get("price_source_binding", {})
        # cr.md 8.63: v1 names one partition, v2 names the window's partition set;
        # either way the value is the one the family binds, so a v2 config resolves
        # instead of failing as "no data checksum".
        return binding.get("data_checksum_sha256") or binding.get("set_digest_sha256")
    return None


def _request_relative_path(request_generation_id: str, run_id: str) -> Path:
    return (
        Path("research_runs") / "requests" / f"request={request_generation_id}"
        / f"run={run_id}" / "manifest.json"
    )


def _state_relative_path(request_generation_id: str, run_id: str, stage: str) -> Path:
    stage_number = f"{_DEFAULT_STAGE_PLAN.index(stage):02d}"
    return (
        Path("research_runs") / "states" / f"request={request_generation_id}"
        / f"run={run_id}" / f"stage={stage_number}" / "manifest.json"
    )


def _result_relative_path(
    request_generation_id: str, run_id: str, result_generation_id: str
) -> Path:
    return (
        Path("research_runs") / "results" / f"request={request_generation_id}"
        / f"run={run_id}" / f"result={result_generation_id}" / "manifest.json"
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractError("malformed research ledger manifest") from exc
    if not isinstance(payload, dict):
        raise ContractError("research ledger manifest must be an object")
    return payload
