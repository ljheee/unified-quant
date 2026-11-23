#!/usr/bin/env python3
"""Publish diagnostic financial factors from explicit Tushare source generations."""
from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

from uq.errors import ContractError
from uq.models.tushare_factor_candidates import _canonical_calendar
from uq.models.tushare_financial_candidates import (
    FinancialFactorCandidateStore,
    build_financial_factor_candidates,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--bars-root", type=Path, required=True)
    parser.add_argument("--candidate-root", type=Path, required=True)
    parser.add_argument("--snapshot-generations-json", type=Path, required=True)
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    args = parser.parse_args(argv)
    try:
        if args.end_date < args.start_date:
            raise ContractError("financial candidate end date precedes start date")
        generations = json.loads(args.snapshot_generations_json.read_text(encoding="utf-8"))
        sessions, _ = _canonical_calendar(args.bars_root)
        selected = [day for day in sessions if args.start_date <= day <= args.end_date]
        bundle = build_financial_factor_candidates(
            source_root=args.source_root, bars_root=args.bars_root,
            snapshot_generations=generations, decision_sessions=selected,
        )
        manifest = FinancialFactorCandidateStore(args.candidate_root).publish(bundle)
        FinancialFactorCandidateStore(args.candidate_root).read(
            manifest["generation_id"], source_root=args.source_root, bars_root=args.bars_root,
        )
    except (ContractError, OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "financial_candidate_rejected", "errors": [str(exc)]}, sort_keys=True))
        return 2
    print(json.dumps({"status": "diagnostic_published", "generation_id": manifest["generation_id"],
                      "row_count": manifest["factor_artifact"]["row_count"],
                      "strict_pit_eligible": False}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
