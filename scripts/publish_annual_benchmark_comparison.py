#!/usr/bin/env python3
"""Publish a strategy-versus-costed-benchmark annual comparison."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from uq.evaluation.market_regime import read_market_regime_evaluation_inputs
from uq.evaluation.report import EvaluationReportStore, paired_backtest_inputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--strategy-generation", required=True)
    parser.add_argument("--strategy-digest", required=True)
    parser.add_argument("--benchmark-generation", required=True)
    parser.add_argument("--benchmark-digest", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--market-regime-root", type=Path)
    parser.add_argument("--market-regime-generation")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if ((args.market_regime_root is None)
            != (args.market_regime_generation is None)):
        parser.error(
            "--market-regime-root and --market-regime-generation must be supplied together"
        )
    regimes = None
    regime_binding = None
    if args.market_regime_root is not None:
        regimes, regime_binding = read_market_regime_evaluation_inputs(
            args.market_regime_root,
            args.market_regime_generation,
            start=args.start,
            end=args.end,
        )
    daily, bindings = paired_backtest_inputs(
        args.data_root,
        args.strategy_generation,
        args.data_root,
        args.benchmark_generation,
        start=args.start,
        end=args.end,
        regimes=regimes,
        regime_binding=regime_binding,
    )
    bindings["annual_benchmark_comparison"] = {
        "label": args.label,
        "strategy_result_generation_id": args.strategy_generation,
        "strategy_result_manifest_digest_sha256": args.strategy_digest,
        "benchmark_result_generation_id": args.benchmark_generation,
        "benchmark_result_manifest_digest_sha256": args.benchmark_digest,
        "same_cost_market_actions_tax_and_execution_bindings": True,
        "benchmark_membership_precision": "monthly_approximation",
    }
    report = EvaluationReportStore(args.data_root).publish(daily, input_bindings=bindings)
    restored, _ = EvaluationReportStore(args.data_root).read(report["generation_id"])
    if restored != report:
        raise SystemExit("annual benchmark comparison readback changed")
    output = {
        "generation_id": report["generation_id"],
        "metrics": report["metrics"],
        "input_bindings": bindings,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
