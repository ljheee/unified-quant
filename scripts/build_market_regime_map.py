#!/usr/bin/env python3
"""Build and publish a retrospective up/down/sideways market-state map."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from uq.errors import ContractError
from uq.evaluation.market_regime import MarketRegimeStore, build_market_regime_map


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--benchmark-weight-root", type=Path, required=True)
    parser.add_argument("--benchmark-weight-generation", required=True)
    parser.add_argument("--benchmark-result-generation", required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--sideways-return-threshold", type=float, default=0.002)
    parser.add_argument("--minimum-paired-instruments", type=int, default=1_000)
    parser.add_argument("--report-out", type=Path)
    args = parser.parse_args(argv)
    try:
        report = build_market_regime_map(
            data_root=args.data_root,
            benchmark_weight_root=args.benchmark_weight_root,
            benchmark_weight_generation=args.benchmark_weight_generation,
            benchmark_result_generation=args.benchmark_result_generation,
            sideways_return_threshold=args.sideways_return_threshold,
            minimum_paired_instruments=args.minimum_paired_instruments,
        )
        store = MarketRegimeStore(args.output_root)
        published = store.publish(report)
        restored = store.read(published["generation_id"])
        if restored != published:
            raise ContractError("market-regime readback changed")
    except (ContractError, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({
            "status": "market_regime_rejected",
            "errors": [str(exc)],
        }, sort_keys=True))
        return 2
    output = {
        "status": "market_regime_published",
        "generation_id": published["generation_id"],
        "window_start": published["window_start"],
        "window_end": published["window_end"],
        "session_count": published["session_count"],
        "classification": published["classification"],
        "summary": published["summary"],
        "input_bindings": published["source_bindings"],
    }
    encoded = json.dumps(output, indent=2, sort_keys=True) + "\n"
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
