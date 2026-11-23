#!/usr/bin/env python3
"""Publish an independently recomputable, reset-capital multi-fold comparison."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from uq.errors import ContractError
from uq.evaluation.multifold_comparison import MultifoldComparisonStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan-root', type=Path, required=True)
    parser.add_argument('--plan-generation', required=True)
    parser.add_argument('--baseline-attempt', type=Path, required=True)
    parser.add_argument('--candidate-attempt', type=Path, required=True)
    parser.add_argument('--fold-report-manifest', type=Path, action='append', required=True,
                        help='One published linear/LightGBM manifest.json per fold, in plan order')
    parser.add_argument('--output-root', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        fold_reports = []
        for path in args.fold_report_manifest:
            if (path.name != 'manifest.json' or path.parent.parent.name != 'research_evaluations'
                    or not path.parent.name.startswith('generation=')):
                raise ContractError('fold report path must be research_evaluations/generation=<id>/manifest.json')
            fold_reports.append({'root': str(path.parent.parent.parent),
                                 'generation_id': path.parent.name.removeprefix('generation=')})
        document = MultifoldComparisonStore(args.output_root).publish(
            plan_root=args.plan_root, plan_generation_id=args.plan_generation,
            baseline_attempt_path=args.baseline_attempt, candidate_attempt_path=args.candidate_attempt,
            fold_reports=fold_reports,
        )
    except (ContractError, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({'status': 'multifold_comparison_rejected', 'errors': [str(exc)]}, sort_keys=True))
        return 2
    print(json.dumps({
        'status': 'multifold_comparison_published', 'generation_id': document['generation_id'],
        'capital_semantics': document['capital_semantics'],
        'reinvested_metrics': document['reinvested_metrics'],
    }, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
