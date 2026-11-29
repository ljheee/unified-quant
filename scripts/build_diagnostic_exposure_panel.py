#!/usr/bin/env python3
"""Build a local diagnostic industry/market-cap/liquidity exposure panel.

This command reads only already-published Tushare dependency snapshots. It does
not fetch data, sign a quality decision, or publish an owning exposure store.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import uuid
from pathlib import Path

import pyarrow.parquet as parquet

from uq.errors import ContractError
from uq.models.tushare_exposure_panel import build_tushare_industry_exposure_panel


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--bars-root", type=Path, required=True)
    parser.add_argument("--start", type=dt.date.fromisoformat)
    parser.add_argument("--end", type=dt.date.fromisoformat)
    parser.add_argument("--out-parquet", type=Path, required=True)
    parser.add_argument("--report-out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if (
            args.out_parquet.exists()
            or args.out_parquet.is_symlink()
            or args.report_out.exists()
            or args.report_out.is_symlink()
        ):
            raise ContractError("exposure panel output already exists")
        bundle = build_tushare_industry_exposure_panel(
            source_root=args.source_root,
            bars_root=args.bars_root,
            start_date=args.start,
            end_date=args.end,
        )
        args.out_parquet.parent.mkdir(parents=True, exist_ok=True)
        staging = args.out_parquet.with_name(
            f".{args.out_parquet.name}.{uuid.uuid4().hex}.tmp"
        )
        bundle.exposures.to_parquet(staging, index=False)
        metadata = parquet.read_metadata(staging)
        if (
            metadata.num_rows != len(bundle.exposures)
            or metadata.schema.names != bundle.exposures.columns.tolist()
        ):
            raise ContractError("exposure panel readback mismatch")
        os.replace(staging, args.out_parquet)
        checksum = hashlib.sha256(args.out_parquet.read_bytes()).hexdigest()
        report = {
            **bundle.manifest,
            "data_checksum_sha256": checksum,
            "parquet_path": str(args.out_parquet),
        }
        report.pop("created_at", None)
        report["report_checksum_sha256"] = hashlib.sha256(
            (json.dumps(report, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        ).hexdigest()
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except (ContractError, OSError, ValueError) as exc:
        print(json.dumps(
            {"status": "exposure_panel_rejected", "error": str(exc)},
            ensure_ascii=False,
        ))
        return 2
    print(json.dumps({
        "status": "exposure_panel_built",
        "rows": report["rows"],
        "sessions": report["sessions"],
        "instruments": report["panel_instruments"],
        "data_checksum_sha256": checksum,
        "out": str(args.out_parquet),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
