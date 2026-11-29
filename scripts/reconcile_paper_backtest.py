#!/usr/bin/env python3
"""Compare reviewed fills or v2/v4 and v3/v5 paper/backtest accounts."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from uq.errors import ContractError
from uq.evaluation.paper_reconciliation import (
    compare_published_execution, compare_published_execution_window,
)
from uq.evaluation.paper_read_cache import install_paper_read_caches
from uq.evaluation.paper_v4_reconciliation import (
    compare_published_v4_paper_backtest_window,
    compare_published_v5_paper_backtest_window,
    compare_published_v5_paper_execution_v4_window,
)

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backtest-root', type=Path, required=True)
    parser.add_argument('--backtest-generation', required=True)
    parser.add_argument('--paper-root', type=Path, required=True)
    paper_input = parser.add_mutually_exclusive_group(required=True)
    paper_input.add_argument('--paper-generation')
    paper_input.add_argument('--paper-generations-json', type=Path,
                             help='JSON array with one paper result ID per backtest decision date')
    paper_input.add_argument('--paper-pairs-json', type=Path,
                             help='JSON array of v2 execution result/state generation pairs')
    parser.add_argument('--target-root', type=Path, help='target-weight store; defaults to backtest root')
    parser.add_argument('--budget-json', type=Path, required=True)
    parser.add_argument('--paper-action-root', type=Path, help='v4 paper action and facts store')
    parser.add_argument('--paper-market-root', type=Path, help='v4 paper market store')
    parser.add_argument('--account-budget-json', type=Path,
                        help='five v4 or ten v5 explicit account gap budgets')
    parser.add_argument('--account-version', type=int, choices=(4, 5), default=4,
                        help='account comparison version for --paper-pairs-json')
    parser.add_argument('--paper-tax-review-json', type=Path,
                        help='issuer review document required for v5 account comparison')
    parser.add_argument('--paper-execution-version', type=int, choices=(2, 3, 4),
                        default=None,
                        help='owning paper chain version for --paper-pairs-json; defaults by account version')
    parser.add_argument('--read-cache', action='store_true',
                        help='cache each immutable paper record after one full validation')
    args = parser.parse_args(argv)
    try:
        if args.read_cache:
            install_paper_read_caches()
        budget = json.loads(args.budget_json.read_text(encoding='utf-8'))
        common = dict(backtest_root=args.backtest_root,
                      backtest_generation=args.backtest_generation,
                      paper_root=args.paper_root, budget=budget,
                      target_root=args.target_root)
        if args.paper_pairs_json is not None:
            if (args.paper_action_root is None or args.paper_market_root is None
                    or args.account_budget_json is None):
                raise ContractError('v4 comparison requires paper action/market roots and account budget')
            pairs = json.loads(args.paper_pairs_json.read_text(encoding='utf-8'))
            paper_execution_version = (
                args.paper_execution_version
                if args.paper_execution_version is not None
                else (3 if args.account_version == 5 else 2)
            )
            account_budget = json.loads(args.account_budget_json.read_text(encoding='utf-8'))
            account_inputs = dict(
                backtest_root=args.backtest_root,
                backtest_generation=args.backtest_generation,
                paper_root=args.paper_root, paper_pairs=pairs,
                paper_action_root=args.paper_action_root,
                paper_market_root=args.paper_market_root,
                target_root=args.target_root, fill_budget=budget,
                account_budget=account_budget,
            )
            if args.account_version == 5 and paper_execution_version == 4:
                if args.paper_tax_review_json is None:
                    raise ContractError('v5 comparison requires --paper-tax-review-json')
                report = compare_published_v5_paper_execution_v4_window(
                    **account_inputs, tax_review_path=args.paper_tax_review_json,
                )
            elif args.account_version == 5:
                if paper_execution_version != 3:
                    raise ContractError('v5 account comparison requires paper execution v3 or v4')
                if args.paper_tax_review_json is None:
                    raise ContractError('v5 comparison requires --paper-tax-review-json')
                report = compare_published_v5_paper_backtest_window(
                    **account_inputs, tax_review_path=args.paper_tax_review_json,
                )
            else:
                if paper_execution_version != 2:
                    raise ContractError('v4 account comparison requires paper execution v2')
                report = compare_published_v4_paper_backtest_window(**account_inputs)
        elif args.paper_generations_json is not None:
            generations = json.loads(args.paper_generations_json.read_text(encoding='utf-8'))
            report = compare_published_execution_window(
                **common, paper_generations=generations)
        else:
            report = compare_published_execution(**common,
                                                 paper_generation=args.paper_generation)
    except (ContractError, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({'status': 'reconciliation_rejected', 'errors': [str(exc)]}, sort_keys=True))
        return 2
    print(json.dumps({'status': 'diagnostic_ready', 'report': report}, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
