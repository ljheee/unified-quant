#!/usr/bin/env python3
"""Publish a source-computed diagnostic NAV attribution report."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from uq.errors import ContractError
from uq.evaluation.attribution_store import NavAttributionStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backtest-root", type=Path, required=True)
    parser.add_argument("--backtest-generation", required=True)
    parser.add_argument("--report-root", type=Path, required=True)
    parser.add_argument("--project-root", type=Path, default=Path.cwd())
    parser.add_argument("--factor-exposure-generation-id")
    parser.add_argument("--factor-exposure-root", type=Path)
    args = parser.parse_args(argv)
    try:
        if ((args.factor_exposure_generation_id is None)
                != (args.factor_exposure_root is None)):
            raise ContractError(
                "factor exposure generation and root must be supplied together"
            )
        store = NavAttributionStore(args.report_root)
        manifest = store.publish(
            backtest_root=args.backtest_root,
            backtest_generation=args.backtest_generation,
            project_root=args.project_root,
            factor_exposure_generation_id=args.factor_exposure_generation_id,
            factor_exposure_root=args.factor_exposure_root,
        )
    except (ContractError, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"status": "attribution_rejected", "errors": [str(exc)]},
                         ensure_ascii=False, sort_keys=True))
        return 2
    print(json.dumps({
        "status": "diagnostic_published", "generation_id": manifest["generation_id"],
        "session_count": manifest["window"]["session_count"],
        "publication_scope": manifest["publication_scope"],
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
