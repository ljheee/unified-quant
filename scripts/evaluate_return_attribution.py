#!/usr/bin/env python3
"""Recompute NAV, security, industry and cost attribution from a reviewed v3/v4 backtest."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from uq.errors import ContractError
from uq.evaluation.attribution import evaluate_published_attribution


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backtest-root', type=Path, required=True)
    parser.add_argument('--backtest-generation', required=True)
    parser.add_argument('--factor-exposure-generation-id')
    parser.add_argument('--factor-exposure-root', type=Path)
    args = parser.parse_args(argv)
    try:
        if ((args.factor_exposure_generation_id is None)
                != (args.factor_exposure_root is None)):
            raise ContractError(
                'factor exposure generation and root must be supplied together'
            )
        report = evaluate_published_attribution(
            backtest_root=args.backtest_root,
            backtest_generation=args.backtest_generation,
            factor_exposure_generation_id=args.factor_exposure_generation_id,
            factor_exposure_root=args.factor_exposure_root,
        )
    except (ContractError, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({'status': 'attribution_rejected', 'errors': [str(exc)]}, sort_keys=True))
        return 2
    print(json.dumps({'status': 'diagnostic_ready', 'report': report}, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
