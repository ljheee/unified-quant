#!/usr/bin/env python3
"""Write a read-only, retrospective dividend-tax source coverage report."""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

from uq.backtest.dividend_tax_input_audit import audit_dividend_tax_inputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dividend-root", type=Path, required=True)
    parser.add_argument("--source-snapshot-root", type=Path,
                        help="optional checksum-verified Tushare dividend response store")
    parser.add_argument("--announcement-start", type=date.fromisoformat, required=True)
    parser.add_argument("--announcement-end", type=date.fromisoformat, required=True)
    parser.add_argument("--ex-start", type=date.fromisoformat, required=True)
    parser.add_argument("--ex-end", type=date.fromisoformat, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    report = audit_dividend_tax_inputs(
        args.dividend_root, announcement_start=args.announcement_start,
        announcement_end=args.announcement_end, ex_start=args.ex_start, ex_end=args.ex_end,
        source_snapshot_root=args.source_snapshot_root,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as target:
        json.dump(report, target, ensure_ascii=False, sort_keys=True, indent=2)
        target.write("\n")
    print(json.dumps({
        "status": report["status"], "out": str(args.out),
        "ex_date_key_count": report["ex_date_key_count"], "counts": report["counts"],
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
