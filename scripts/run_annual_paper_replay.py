#!/usr/bin/env python3
"""Run one annual model through the continuous v5 paper-execution chain."""

from __future__ import annotations

import argparse
import importlib.util
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from uq.contracts.model_layer import create_reviewed_quality_decision
from uq.errors import ContractError
from uq.evaluation.paper_read_cache import install_paper_read_caches
from uq.execution.market_dataset_publisher import MarketDatasetPublisher
from uq.execution.market_source import PublishedPaperV5MarketData
from uq.execution.stores import (
    ExecutionConfigV3Store,
    ExecutionResultV3Store,
    OrderPlanV3Store,
    PaperPortfolioStateV3Store,
)
from uq.execution.v5_stage_adapter import PaperV5StageAdapter
from uq.portfolio.builder import TargetWeightStore
from uq.research_chain.cli import _CommandDecisionProvider
from uq.research_chain.owning_contracts import BacktestConfigStore
from uq.research_chain.resolver import FileResearchRunStore, ResolvedExecutionPlan
from uq.risk.contracts import risk_contract_identities

_DIAGNOSTIC_REVIEW_KEYS = {}


def _provider(path: Path):
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError("paper quality provider document is unavailable") from exc
    command = document.get("provider_command") if isinstance(document, dict) else None
    if (document.get("provider_id") != "external-model-quality-reviewer-v1"
            or not isinstance(command, list) or not command
            or not all(isinstance(item, str) and item for item in command)):
        raise ContractError("paper quality provider document is invalid")
    return _CommandDecisionProvider(
        command=command,
        provider_config_ref=document.get(
            "provider_config_ref", "annual-paper-replay"
        ),
    )


def _diagnostic_reviewer_key(project_root: Path) -> Path:
    cached = _DIAGNOSTIC_REVIEW_KEYS.get(project_root)
    if cached is not None:
        return cached[1]
    key_module_path = project_root / "tests" / "review_key.py"
    spec = importlib.util.spec_from_file_location(
        "annual_paper_replay_test_review_key", key_module_path
    )
    if spec is None or spec.loader is None:
        raise ContractError("diagnostic reviewer key module is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    key = getattr(module, "REVIEWER_PRIVATE_KEY", None)
    if not isinstance(key, Path):
        raise ContractError("diagnostic reviewer key module has no private key")
    _DIAGNOSTIC_REVIEW_KEYS[project_root] = (module, key)
    return key


def _quality_sources(provider=None, *, project_root: Path | None = None) -> dict:
    binding_types = {
        "execution_config": "execution_config_v3",
        "order_plan": "order_plan_v3",
        "execution_result": "execution_result_v3",
        "paper_portfolio_state": "paper_portfolio_state_v3",
    }
    checks = {
        "execution_config_v3": [
            "schema_valid", "event_calendar_facts_readback",
            "issuer_tax_review_readback", "risk_decision_bound",
        ],
        "order_plan_v3": [
            "schema_valid", "config_lineage_readback", "action_binding_match",
            "tax_opening_replayed", "payload_checksum",
        ],
        "execution_result_v3": [
            "schema_valid", "plan_lineage_readback", "action_binding_match",
            "tax_result_replayed", "payload_checksum",
        ],
        "paper_portfolio_state_v3": [
            "schema_valid", "result_lineage_readback",
            "action_book_snapshot_readback", "tax_book_transition_replayed",
            "claims_nav_reconciled", "payload_checksum",
        ],
    }

    def make(family: str):
        binding_type = binding_types[family]
        if provider is not None:
            def resolve(generation: str, content: str | None = None) -> dict:
                return provider.resolve(
                    binding_type=binding_type,
                    subject_generation_id=generation,
                    subject_manifest_digest_sha256=content or generation,
                    output_family=family,
                    provider_config_ref=provider.provider_config_ref,
                )
            return resolve

        if project_root is None:
            raise ContractError("diagnostic quality mode requires a project root")
        private_key = _diagnostic_reviewer_key(project_root)

        def resolve(generation: str, content: str | None = None) -> dict:
            return create_reviewed_quality_decision(
                binding_type=binding_type,
                policy="reject_all",
                status="passed",
                checks=[
                    {
                        "name": name,
                        "threshold": True,
                        "observed": True,
                        "level": "error",
                        "result": "passed",
                    }
                    for name in checks[binding_type]
                ],
                errors=[],
                warnings=[],
                producer_code_fingerprint="a" * 64,
                private_key_pem=private_key,
                subject_generation_id=generation,
                subject_content_sha256=content or generation,
            )
        return resolve

    return {family: make(family) for family in binding_types}


def _risk_source(project_root: Path, risk_policy_binding: dict):
    template = json.loads(
        (
            project_root
            / "config/schemas/fixtures/paper-execution/risk_decision-valid.json"
        ).read_text(encoding="utf-8")
    )

    def source(decision_date: str, config_generation_id: str, context) -> dict:
        decision = dict(template)
        decision["decision_scope"] = "order_submission"
        decision["action"] = "allow"
        decision["as_of_date"] = decision_date
        decision["visible_through"] = f"{context['execution_date']}T15:00:00+08:00"
        decision["binding_config_generation_id"] = config_generation_id
        decision["risk_policy_binding"] = dict(risk_policy_binding)
        decision["generation_id"], decision["manifest_digest_sha256"] = (
            risk_contract_identities(decision, schema_name="risk_decision")
        )
        return decision

    return source


def _template(
    *,
    config: dict,
    market: PublishedPaperV5MarketData,
    sessions: list[date],
    project_root: Path,
) -> dict:
    fixture = json.loads(
        (
            project_root
            / "config/schemas/fixtures/paper-execution/execution_config-valid.json"
        ).read_text(encoding="utf-8")
    )
    risk_template = json.loads(
        (
            project_root
            / "config/schemas/fixtures/paper-execution/risk_decision-valid.json"
        ).read_text(encoding="utf-8")
    )
    corporate_model = dict(config["corporate_action_model"])
    corporate_model["cash_amount_basis"] = "issuer_reviewed_gross"
    price_policy = dict(fixture["price_policy"])
    price_policy["order_pricing_basis"] = "execution_open_replay"
    fee_policy = dict(fixture["fee_policy"])
    fee_policy["transfer_fee_rate"] = 0.0
    return {
        "template_version": "4.0.0",
        "status": "reviewed",
        "mode": "paper",
        "market": "cn_a",
        "state_mode_policy": "initial_then_continuation",
        "lot_size": 100,
        "quantity_policy": fixture["quantity_policy"],
        "fee_policy": fee_policy,
        "price_policy": price_policy,
        "initial_state": {
            "holdings": [],
            "cash": config["initial_capital"],
            "valuation_price_basis": "decision_close_estimate",
        },
        "market_data_binding": market.bindings()["bars_daily_v2"],
        "calendar_binding": market.bindings()["trading_calendar_snapshot_v1"],
        "suspension_binding": market.bindings()["suspension_snapshot_v1"],
        "corporate_action_binding": market.v4_action_binding(),
        "action_calendar_binding": market.v4_action_calendar_binding(),
        "execution_facts_binding": market.v4_execution_facts_binding(),
        "risk_policy_binding": risk_template["risk_policy_binding"],
        "data_delay_policy": "delayed_replay",
        "data_delay_reason": "diagnostic annual paper replay",
        "serialization_profiles": {
            "manifest": "json-canonical-v1", "payload": "parquet-v1",
        },
        "corporate_action_model": corporate_model,
        "paper_window_start_date": sessions[0].isoformat(),
        "paper_window_end_date": sessions[-1].isoformat(),
        "dividend_tax_review_binding": market.v5_tax_review_binding(),
        "dividend_tax_account_model": config["dividend_tax_account_model"],
    }


def run_paper(
    *,
    project_root: Path,
    data_root: Path,
    paper_market_root: Path,
    target_root: Path,
    target_report_path: Path,
    model: str,
    paper_window_end_date: str,
    paper_root: Path,
    run_root: Path,
    quality_mode: str,
    quality_provider_path: Path | None,
    tax_review_path: Path,
    config_generation_id: str,
    paper_action_generation_id: str,
    paper_action_checksum_sha256: str,
    paper_action_calendar_generation_id: str,
    paper_action_calendar_checksum_sha256: str,
) -> dict:
    install_paper_read_caches()
    target_report = json.loads(target_report_path.read_text(encoding="utf-8"))
    publications = target_report["publications"][model]
    decision_dates = sorted(publications)
    config = BacktestConfigStore(data_root).read_manifest(config_generation_id)
    starts, ends = decision_dates[0], paper_window_end_date
    market = PublishedPaperV5MarketData(
        MarketDatasetPublisher(paper_market_root),
        window_start=date.fromisoformat(starts),
        window_end=date.fromisoformat(ends),
        action_root=data_root,
        action_generation_id=paper_action_generation_id,
        action_checksum_sha256=paper_action_checksum_sha256,
        action_calendar_generation_id=paper_action_calendar_generation_id,
        action_calendar_checksum_sha256=paper_action_calendar_checksum_sha256,
        execution_facts_binding=config["execution_facts_binding"],
        tax_review_path=tax_review_path,
    )
    sessions = market.sessions()
    if [date.isoformat() for date in sessions[:-1]] != decision_dates:
        raise ContractError("paper governed sessions do not match target decision dates")
    template = _template(
        config=config, market=market, sessions=sessions, project_root=project_root,
    )
    if quality_mode == "external-command":
        if quality_provider_path is None:
            raise ContractError("external quality mode requires --quality-provider-json")
        provider = _provider(quality_provider_path)
    else:
        provider = None
    common = dict(action_root=data_root, market_root=paper_market_root,
                  tax_review_path=tax_review_path)
    adapter = PaperV5StageAdapter(
        template,
        market=market,
        config_store=ExecutionConfigV3Store(paper_root, **common),
        plan_store=OrderPlanV3Store(paper_root, **common),
        result_store=ExecutionResultV3Store(paper_root, **common),
        state_store=PaperPortfolioStateV3Store(paper_root, **common),
    )
    manifests, frames = {}, {}
    for day in decision_dates:
        manifest, frame = TargetWeightStore(target_root).read(
            publications[day]["generation_id"], day,
        )
        manifests[day], frames[day] = manifest, frame
    definition_generation_id = next(iter(manifests.values()))[
        "portfolio_definition_generation_id"
    ]
    portfolio = SimpleNamespace(
        definition_manifest={"generation_id": definition_generation_id},
        target_weight_frames=frames,
        target_weight_manifests=manifests,
    )
    request_id = f"{model}-annual-paper".encode()
    import hashlib
    request_generation = hashlib.sha256(request_id).hexdigest()
    run_id = "22222222-2222-4222-8222-222222222222"
    plan = ResolvedExecutionPlan(
        request={
            "contract_version": 11,
            "request_content_generation_id": request_generation,
            "run_id": run_id,
        },
        request_manifest_digest_sha256=request_generation,
        stage_plan_sha256="c" * 64,
        stage_bindings=(),
        resolved_execution_plan_sha256="d" * 64,
    )
    run_root.mkdir(parents=True, exist_ok=True)
    result = adapter.run(
        plan,
        portfolio_stage_result=portfolio,
        decision_dates=decision_dates,
        market=market,
        quality_decisions=_quality_sources(provider, project_root=project_root),
        run_store=FileResearchRunStore(run_root),
        risk_decision_source=_risk_source(
            project_root, template["risk_policy_binding"]
        ),
        runner_identity={
            "code_fingerprint": "e" * 64,
            "environment_profile": "diagnostic-locked-test-key",
            "lock_digest_sha256": "f" * 64,
        },
        created_at="2026-11-29T00:00:00+00:00",
    )
    final_state, final_frame = adapter.state_store.read(
        result.bindings[-1]["generation_id"]
    )
    return {
        "kind": "annual_paper_replay",
        "record_version": 1,
        "model": model,
        "decision_date_count": len(decision_dates),
        "binding_count": len(result.bindings),
        "published_state_generation_id": result.published_state.manifest_digest_sha256,
        "final_state_generation_id": final_state["generation_id"],
        "final_state_date": final_state["state_date"],
        "final_portfolio_value_cny": final_state["portfolio_value_cny"],
        "final_cash_cny": final_state["cash"],
        "final_dividend_tax_payable_cny": final_state["dividend_tax_payable_cny"],
        "bindings": result.bindings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=Path.cwd())
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--paper-market-root", type=Path, required=True)
    parser.add_argument("--target-root", type=Path, required=True)
    parser.add_argument("--target-report", type=Path, required=True)
    parser.add_argument("--model", choices=("qlib_linear", "lightgbm"), required=True)
    parser.add_argument("--paper-window-end-date", required=True)
    parser.add_argument("--paper-root", type=Path, required=True)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument(
        "--quality-mode",
        choices=("diagnostic-test-key", "external-command"),
        default="external-command",
    )
    parser.add_argument("--quality-provider-json", type=Path)
    parser.add_argument("--tax-review-json", type=Path, required=True)
    parser.add_argument("--config-generation-id", required=True)
    parser.add_argument("--paper-action-generation-id", required=True)
    parser.add_argument("--paper-action-checksum-sha256", required=True)
    parser.add_argument("--paper-action-calendar-generation-id", required=True)
    parser.add_argument("--paper-action-calendar-checksum-sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    result = run_paper(
        project_root=args.project_root.resolve(),
        data_root=args.data_root.resolve(),
        paper_market_root=args.paper_market_root.resolve(),
        target_root=args.target_root.resolve(),
        target_report_path=args.target_report.resolve(),
        model=args.model,
        paper_window_end_date=args.paper_window_end_date,
        paper_root=args.paper_root.resolve(),
        run_root=args.run_root.resolve(),
        quality_mode=args.quality_mode,
        quality_provider_path=(
            None
            if args.quality_provider_json is None
            else args.quality_provider_json.resolve()
        ),
        tax_review_path=args.tax_review_json.resolve(),
        config_generation_id=args.config_generation_id,
        paper_action_generation_id=args.paper_action_generation_id,
        paper_action_checksum_sha256=args.paper_action_checksum_sha256,
        paper_action_calendar_generation_id=args.paper_action_calendar_generation_id,
        paper_action_calendar_checksum_sha256=args.paper_action_calendar_checksum_sha256,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "out": str(args.out),
        "binding_count": result["binding_count"],
        "final_portfolio_value_cny": result["final_portfolio_value_cny"],
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
