"""Publish a continuous reviewed v4 paper chain through the v2 owning stores."""

from __future__ import annotations

from datetime import date
from typing import Any, Callable, Mapping, Sequence

import pandas as pd

from ..contracts.model_layer import initial_state_provenance_sha256, paper_execution_identities
from ..errors import ContractError
from ..risk.contracts import risk_contract_identities
from ..risk.publication import ConfigPublicationBinding
from ..research_chain.adapters import build_stage_state
from .stage_adapter import (
    PaperExecutionStageAdapter, PaperExecutionStageResult, _publish_once,
    _restate_family,
)
from .v4_session import build_v4_order_plan, build_v4_paper_session


class PaperV4StageAdapter(PaperExecutionStageAdapter):
    """Run every governed decision session with v4 entitlements and v2 stores.

    The caller supplies a v4 template and the separate owning stores. Research
    request version routing is a separate boundary; older requests keep their
    existing stage adapter.
    """

    def _verify_v4_template(self, market: Any) -> None:
        actual = market.bindings()
        fields = {
            "market_data_binding": "bars_daily_v2",
            "calendar_binding": "trading_calendar_snapshot_v1",
            "suspension_binding": "suspension_snapshot_v1",
            "corporate_action_binding": "corporate_action_events",
            "action_calendar_binding": "action_calendar",
            "execution_facts_binding": "execution_facts",
        }
        for field, source in fields.items():
            if self.template.get(field) != actual.get(source):
                raise ContractError(f"v4 paper template {field} differs from owning input")
        if not isinstance(self.template.get("corporate_action_model"), Mapping):
            raise ContractError("v4 paper template lacks its company-action model")

    def _v4_config(
        self, *, execution_id: str, decision_day: str, execution_day: str,
        target_manifest: Mapping[str, Any], previous_state: Mapping[str, Any] | None,
        market: Any, run_id: str, created_at: str,
    ) -> dict[str, Any]:
        template = self.template
        execution_version = (
            4 if template.get("template_version") == "5.0.0" else 2
        )
        if previous_state is None:
            holdings, cash = self.initial_holdings_and_cash()
            initial: dict[str, Any] | None = {
                "holdings": holdings,
                "cash": cash,
                "valuation_price_basis": template["initial_state"]["valuation_price_basis"],
            }
            initial["provenance_sha256"] = initial_state_provenance_sha256(initial)
            input_state = None
        else:
            initial = None
            input_state = {
                "family": f"paper_portfolio_state_v{execution_version}",
                "generation_id": previous_state["generation_id"],
                "manifest_digest_sha256": previous_state["manifest_digest_sha256"],
                "as_of_date": previous_state["state_date"],
            }
        decision_session = date.fromisoformat(decision_day)
        execution_session = date.fromisoformat(execution_day)
        config = {
            "contract_version": execution_version,
            "schema_version": (
                "4.0.0" if execution_version == 4 else "1.0.0"
            ),
            "execution_id": execution_id,
            "mode": "paper",
            "state_mode": "initial" if previous_state is None else "continuation",
            "market": template["market"],
            "decision_date": decision_day,
            "execution_date": execution_day,
            "target_weights_binding": {
                "family": "target_weights_v1",
                "generation_id": target_manifest["generation_id"],
                "manifest_digest_sha256": target_manifest["manifest_digest_sha256"],
            },
            "input_state_binding": input_state,
            "initial_state": initial,
            "market_data_binding": market.bars_binding(decision_session),
            "execution_market_binding": market.bars_binding(execution_session),
            "calendar_binding": _restate_family(
                market.calendar_binding(execution_session), "trading_calendar_v1"
            ),
            "suspension_binding": _restate_family(
                market.suspension_binding(execution_session), "suspension_snapshot_v1"
            ),
            "corporate_action_binding": market.v4_action_binding(),
            "action_calendar_binding": market.v4_action_calendar_binding(),
            "execution_facts_binding": market.v4_execution_facts_binding(),
            "corporate_action_model": dict(template["corporate_action_model"]),
            "risk_decision_binding": None,
            "lot_size": template["lot_size"],
            "fee_policy": dict(template["fee_policy"]),
            "price_policy": dict(template["price_policy"]),
            "quantity_policy": dict(template["quantity_policy"]),
            "data_delay_policy": template["data_delay_policy"],
            "data_delay_reason": template["data_delay_reason"],
            "serialization_profiles": dict(template["serialization_profiles"]),
            "run_id": run_id,
            "created_at": created_at,
            "quality_report_checksum_sha256": "0" * 64,
            "manifest_digest_sha256": "0" * 64,
            "generation_id": "0" * 64,
        }
        if execution_version == 4:
            config["execution_model"] = dict(template["execution_model"])
            config["dividend_tax_review_binding"] = dict(
                template["dividend_tax_review_binding"]
            )
            config["dividend_tax_account_model"] = dict(
                template["dividend_tax_account_model"]
            )
        config["generation_id"], config["manifest_digest_sha256"] = paper_execution_identities(
            config, schema_name="execution_config"
        )
        return config

    def _v4_bindings(
        self, config: Mapping[str, Any], plan: Mapping[str, Any],
        result: Mapping[str, Any], state: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        execution_id = config["execution_id"]
        version = config["contract_version"]
        artifacts = (
            ("execution_config", config, config["manifest_digest_sha256"],
             f"execution-configs-v{version}/{execution_id}/generation={config['generation_id']}"),
            ("order_plan", plan, plan["data_checksum_sha256"],
             f"order-plans-v{version}/{execution_id}/{plan['execution_date']}/generation={plan['generation_id']}"),
            ("execution_result", result, result["data_checksum_sha256"],
             f"execution-results-v{version}/{execution_id}/{result['execution_date']}/generation={result['generation_id']}"),
            ("paper_portfolio_state", state, state["data_checksum_sha256"],
             f"paper-states-v{version}/{execution_id}/{state['state_date']}/generation={state['generation_id']}"),
        )
        return [{
            "output_family": family,
            "generation_id": manifest["generation_id"],
            "manifest_digest_sha256": manifest["manifest_digest_sha256"],
            "data_checksum_sha256": checksum,
            "physical_path": path,
            "quality_decision_checksum_sha256": manifest["quality_report_checksum_sha256"],
            "failure_reason": None,
        } for family, manifest, checksum, path in artifacts]

    def run(
        self, plan: Any, *, portfolio_stage_result: Any,
        decision_dates: Sequence[str], market: Any,
        quality_decisions: Mapping[str, Any], run_store: Any,
        risk_decision_source: Callable[..., Mapping[str, Any]],
        runner_identity: Mapping[str, str], created_at: str,
    ) -> PaperExecutionStageResult:
        if any(store is None for store in (
            self.config_store, self.plan_store, self.result_store, self.state_store,
        )):
            raise ContractError("v4 paper stage requires all four v2 owning stores")
        if market is not self.market:
            raise ContractError("v4 paper stage market differs from its configured source")
        self._verify_v4_template(market)
        sessions = [day.isoformat() for day in market.sessions()]
        dates = list(decision_dates)
        if not dates or dates != sessions[:-1]:
            raise ContractError("v4 paper decisions must cover every governed session before the last")
        for day in dates:
            if (day not in portfolio_stage_result.target_weight_frames
                    or day not in portfolio_stage_result.target_weight_manifests):
                raise ContractError(f"portfolio stage has no target weights for {day}")
            if portfolio_stage_result.target_weight_manifests[day].get("decision_date") != day:
                raise ContractError(f"portfolio target binding has another decision date: {day}")
        for family in ("execution_config", "order_plan", "execution_result", "paper_portfolio_state"):
            if family not in quality_decisions:
                raise ContractError(f"v4 paper stage lacks quality decision for {family}")
        bindings: list[dict[str, Any]] = []
        previous_state: dict[str, Any] | None = None
        previous_frame: pd.DataFrame | None = None
        for position, decision_day in enumerate(dates):
            execution_day = sessions[position + 1]
            target_manifest = portfolio_stage_result.target_weight_manifests[decision_day]
            target_frame = portfolio_stage_result.target_weight_frames[decision_day]
            config = self._v4_config(
                execution_id=self.compute_execution_id(
                    plan.request["request_content_generation_id"],
                    plan.request["run_id"], decision_day,
                ),
                decision_day=decision_day, execution_day=execution_day,
                target_manifest=target_manifest, previous_state=previous_state,
                market=market, run_id=plan.request["run_id"], created_at=created_at,
            )
            risk = dict(risk_decision_source(
                decision_day, config["generation_id"], {
                    "execution_date": execution_day,
                    "state_mode": config["state_mode"],
                    "target_weights_manifest": target_manifest,
                    "target_weights_frame": target_frame,
                    "definition": portfolio_stage_result.definition_manifest,
                },
            ))
            if risk.get("binding_config_generation_id") != config["generation_id"]:
                raise ContractError("v4 paper risk decision binds another config")
            if risk.get("risk_policy_binding") != self.template.get("risk_policy_binding"):
                raise ContractError("v4 paper risk policy lineage mismatch")
            risk_generation, risk_digest = risk_contract_identities(
                risk, schema_name="risk_decision"
            )
            config["risk_decision_binding"] = {
                "family": "risk_decision_v1",
                "generation_id": risk_generation,
                "manifest_digest_sha256": risk_digest,
            }
            config["generation_id"], config["manifest_digest_sha256"] = paper_execution_identities(
                config, schema_name="execution_config"
            )
            if self.risk_decision_store is not None:
                _publish_once(
                    lambda: self.risk_decision_store.publish(risk, {
                        "action": risk["action"],
                        "constraints": risk["constraints"],
                        "decision_digest": risk["decision_digest"],
                        "findings": risk["findings"],
                    }), expected_generation=risk["generation_id"],
                )
            recovered_config = _publish_once(lambda: self.config_store.publish(
                config,
                quality_decision=quality_decisions["execution_config"],
                risk_decision=risk,
                config_publication=ConfigPublicationBinding(
                    decision=risk, config_generation_id=config["generation_id"]
                ),
            ))
            if recovered_config is not None:
                config["generation_id"] = recovered_config
            config = self.config_store.read(config["generation_id"])
            snapshot = None if previous_state is None else previous_state["action_book_snapshot"]
            decision_prices = market.decision_prices(date.fromisoformat(decision_day))
            execution_session = date.fromisoformat(execution_day)
            decision_market = market.execution_market(date.fromisoformat(decision_day))
            execution_market = market.execution_market(execution_session)
            execution_facts = market.execution_facts_for_session(execution_session)
            plan_manifest, plan_frame = build_v4_order_plan(
                config, target_frame, market.new_action_book(snapshot), decision_prices,
                decision_market=decision_market,
                execution_market=execution_market,
                previous_state_manifest=previous_state, previous_state_frame=previous_frame,
                execution_facts=execution_facts,
            )
            recovered_plan = _publish_once(lambda: self.plan_store.publish(
                plan_manifest, plan_frame,
                quality_decision=quality_decisions["order_plan"],
                risk_decision=risk,
            ))
            if recovered_plan is not None:
                plan_manifest["generation_id"] = recovered_plan
            plan_manifest, plan_frame = self.plan_store.read(plan_manifest["generation_id"])
            draft = build_v4_paper_session(
                config, plan_manifest, plan_frame, target_frame,
                market.new_action_book(snapshot), decision_prices,
                execution_market,
                execution_facts,
                decision_market=decision_market,
                suspended=market.suspended(execution_session),
                previous_state_manifest=previous_state,
                previous_state_frame=previous_frame,
            )
            recovered_result = _publish_once(lambda: self.result_store.publish(
                draft.result_manifest, draft.result_frame,
                quality_decision=quality_decisions["execution_result"],
            ))
            if recovered_result is not None:
                draft.result_manifest["generation_id"] = recovered_result
            result, _ = self.result_store.read(draft.result_manifest["generation_id"])
            state_manifest = draft.state_manifest(result)
            recovered_state = _publish_once(lambda: self.state_store.publish(
                state_manifest, draft.state_frame,
                quality_decision=quality_decisions["paper_portfolio_state"],
            ))
            if recovered_state is not None:
                state_manifest["generation_id"] = recovered_state
            state, state_frame = self.state_store.read(state_manifest["generation_id"])
            bindings.extend(self._v4_bindings(config, plan_manifest, result, state))
            previous_state, previous_frame = state, state_frame
        final_state = build_stage_state(
            plan, stage="paper_execution", output_bindings=bindings,
            runner_identity=runner_identity, created_at=created_at,
        )
        published_state = run_store.publish_state(final_state, stage="paper_execution")
        return PaperExecutionStageResult(
            bindings=bindings, decision_dates=dates, published_state=published_state,
        )
