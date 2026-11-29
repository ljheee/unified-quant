#!/usr/bin/env python3
"""Run paired annual v5 continuous accounts from published target weights."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pandas as pd

from uq.backtest.engine import BacktestEngine, BacktestResultStore
from uq.backtest.execution_facts import ExecutionFactsStore, RawExecutionPriceStore
from uq.portfolio.builder import TargetWeightStore
from uq.research_chain.cli import _CommandDecisionProvider, _decision_provider_for_family
from uq.research_chain.owning_contracts import BacktestConfigStore, BacktestMarketDatasetStore
from uq.errors import ContractError


def _provider(path: Path):
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError("backtest-result quality provider is unavailable") from exc
    command = document.get("provider_command") if isinstance(document, dict) else None
    if (document.get("provider_id") != "external-model-quality-reviewer-v1"
            or not isinstance(command, list) or not command
            or not all(isinstance(item, str) and item for item in command)):
        raise ContractError("backtest-result quality provider is invalid")
    return _decision_provider_for_family(
        _CommandDecisionProvider(
            command=command,
            provider_config_ref=document.get(
                "provider_config_ref", "annual-backtest-result-publisher"
            ),
        ),
        "backtest_result",
    )


def _read_target_report(path: Path, expected_sha256: str) -> dict[str, Any]:
    if (
        not isinstance(expected_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
    ):
        raise ContractError("annual target publication hash must be lowercase SHA-256")
    try:
        raw = path.read_bytes()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ContractError("annual target publication report is unavailable") from exc
    actual_sha256 = hashlib.sha256(raw).hexdigest()
    if (actual_sha256 != expected_sha256
            or document.get("kind") != "annual_target_candidate_publication"
            or document.get("partition_count") != 488):
        raise ContractError("annual target publication report identity is invalid")
    return {**document, "_report_sha256": actual_sha256}


def run_paired_backtests(
    *,
    data_root: Path,
    target_root: Path,
    config_generation_id: str,
    target_report_path: Path,
    target_report_sha256: str,
    portfolio_definition_generation_id: str,
    tax_review_path: Path,
    provider_path: Path,
) -> dict[str, Any]:
    config = BacktestConfigStore(data_root).read_manifest(config_generation_id)
    if config.get("contract_version") != 5:
        raise ContractError("annual continuous run requires a v5 config")
    target_report = _read_target_report(target_report_path, target_report_sha256)
    price_binding, prices = RawExecutionPriceStore(data_root).read_window(
        config["start_date"], config["end_date"]
    )
    if price_binding != config["price_source_binding"]:
        raise ContractError("annual raw price window differs from the v5 config")
    prices["date"] = pd.to_datetime(prices["session_date"]).dt.strftime("%Y-%m-%d")
    if prices.duplicated(["date", "instrument"]).any():
        raise ContractError("annual raw price window contains duplicate keys")
    prices = prices.drop(columns=["session_date"]).set_index(["date", "instrument"])
    _, facts = ExecutionFactsStore(data_root).read(
        config["execution_facts_binding"]["generation_id"]
    )
    action = config["corporate_action_binding"]
    events = BacktestMarketDatasetStore(data_root).read_frame(
        action["dataset_generation_id"],
        action["data_checksum_sha256"],
        dataset_type="corporate_action_events",
    )
    target_store = TargetWeightStore(target_root)
    result_provider = _provider(provider_path)
    results = {}
    for model in ("qlib_linear", "lightgbm"):
        publications = target_report["publications"][model]
        weights = {}
        generations = []
        for day in sorted(publications):
            expected = publications[day]
            manifest, frame = target_store.read(expected["generation_id"], day)
            if manifest["decision_date"] != day:
                raise ContractError("target-weight decision date differs")
            weights[day] = frame
            generations.append({
                "decision_date": day,
                "generation_id": manifest["generation_id"],
                "manifest_digest_sha256": manifest["manifest_digest_sha256"],
            })
        manifest, frames = BacktestEngine(data_root).run(
            config=config,
            portfolio_definition={"generation_id": portfolio_definition_generation_id},
            weight_partitions=weights,
            price_panel=prices,
            execution_facts=facts,
            corporate_action_events=events,
            tax_review_path=tax_review_path,
        )
        result_path = BacktestResultStore(data_root).publish(
            manifest,
            frames,
            quality_decision=result_provider,
            target_weight_generations=generations,
        )
        result_generation = result_path.name.removeprefix("result=")
        restored, restored_frames = BacktestResultStore(data_root).read(result_generation)
        if restored["generation_id"] != result_generation:
            raise ContractError("annual backtest result readback identity differs")
        results[model] = {
            "generation_id": restored["generation_id"],
            "manifest_digest_sha256": restored["manifest_digest_sha256"],
            "summary_metrics": restored["summary_metrics"],
            "weight_date_count": len(weights),
            "result_rows": {
                name: len(frame) for name, frame in restored_frames.items()
            },
        }
    return {
        "kind": "annual_continuous_backtest_pair",
        "record_version": 1,
        "config_generation_id": config_generation_id,
        "config_manifest_digest_sha256": config["manifest_digest_sha256"],
        "target_report_sha256": target_report["_report_sha256"],
        "window_start": config["start_date"],
        "window_end": config["end_date"],
        "results": results,
        "scope": (
            "diagnostic continuous accounts with test-key results; shared v5 "
            "market/action/tax/execution inputs; not formal quality approval"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--target-root", type=Path, required=True)
    parser.add_argument("--config-generation-id", required=True)
    parser.add_argument("--target-report", type=Path, required=True)
    parser.add_argument("--target-report-sha256", required=True)
    parser.add_argument("--portfolio-definition-generation-id", required=True)
    parser.add_argument("--tax-review-json", type=Path, required=True)
    parser.add_argument("--quality-provider-json", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    result = run_paired_backtests(
        data_root=args.data_root,
        target_root=args.target_root,
        config_generation_id=args.config_generation_id,
        target_report_path=args.target_report,
        target_report_sha256=args.target_report_sha256,
        portfolio_definition_generation_id=args.portfolio_definition_generation_id,
        tax_review_path=args.tax_review_json,
        provider_path=args.quality_provider_json,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
