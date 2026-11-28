#!/usr/bin/env python3
"""Publish the paired annual continuous-account evaluation report."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from uq.evaluation.report import EvaluationReportStore, paired_backtest_inputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--linear-generation", required=True)
    parser.add_argument("--linear-digest", required=True)
    parser.add_argument("--lightgbm-generation", required=True)
    parser.add_argument("--lightgbm-digest", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--target-report-sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    daily, bindings = paired_backtest_inputs(
        args.data_root,
        args.lightgbm_generation,
        args.data_root,
        args.linear_generation,
        start=args.start,
        end=args.end,
    )
    if bindings["strategy"]["generation_id"] != args.lightgbm_generation:
        raise SystemExit("paired report strategy side is not LightGBM")
    bindings["annual_continuous_pair"] = {
        "baseline": "qlib_linear",
        "candidate": "lightgbm",
        "linear_result_generation_id": args.linear_generation,
        "linear_result_manifest_digest_sha256": args.linear_digest,
        "lightgbm_result_generation_id": args.lightgbm_generation,
        "lightgbm_result_manifest_digest_sha256": args.lightgbm_digest,
        "target_publication_report_sha256": args.target_report_sha256,
        "continuous_account": True,
        "stitched_fold_pnl": False,
        "same_market_actions_tax_execution_and_cost_bindings": True,
    }
    report = EvaluationReportStore(args.data_root).publish(
        daily,
        input_bindings=bindings,
    )
    restored, _ = EvaluationReportStore(args.data_root).read(report["generation_id"])
    if restored != report:
        raise SystemExit("annual continuous comparison readback changed")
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
