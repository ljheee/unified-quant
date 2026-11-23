#!/usr/bin/env python3
"""Explain TDX raw-close/reference gaps with stored dividend ex-date events.

This is a retrospective numerical audit. Disclosure dates in a response fetched
later cannot certify the exact source version visible before a historical open.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

import pandas as pd

from audit_first_observation_prior_close import read_archive
from uq.contracts.canonical_v2 import fsync_dir
from uq.contracts.dividend_events import DividendEventStore
from uq.contracts.gate_contracts import canonical_json, sha256_json
from uq.contracts.paths import reject_symlinks_within
from uq.errors import ContractError
from uq.evaluation.first_observation import reconcile_cash_exdate_differences


def audit(archive_root: Path, archive_generation: str, dividends_root: Path) -> dict[str, Any]:
    archive = read_archive(archive_root, archive_generation)
    differences = [row for row in archive["rows"]
                   if row["tdx_matches_tushare_reference"] is False]
    if not differences:
        raise ContractError("first-observation archive has no TDX/reference differences")
    names = {row["instrument"] for row in differences}
    dates = {row["date"] for row in differences}
    latest = max(dates)
    store = DividendEventStore(dividends_root)
    bindings = []
    relevant = []
    for announcement in store.list_partitions():
        if announcement.isoformat() >= latest:
            continue
        partition = dividends_root / "dividend_events" / announcement.isoformat()
        for filename in ("manifest.json", "events.csv"):
            reject_symlinks_within(dividends_root, partition / filename,
                                   label="first-observation dividend source")
        manifest = store.read_manifest(announcement)
        frame = store.read_events(announcement)
        bindings.append({
            "ann_date": announcement.isoformat(),
            "generation_id": manifest["generation_id"],
            "events_checksum_sha256": manifest["events_artifact"]["checksum_sha256"],
        })
        selected = frame.loc[frame["instrument"].isin(names) & frame["ex_date"].isin(dates)]
        if not selected.empty:
            relevant.append(selected)
    events = pd.concat(relevant, ignore_index=True) if relevant else pd.DataFrame()
    rows = reconcile_cash_exdate_differences(differences, events)
    for row in rows:
        if row["record_id"] is not None:
            matching = [binding for binding in bindings if binding["ann_date"] == row["ann_date"]]
            if len(matching) != 1:
                raise ContractError("dividend record has no unique verified partition")
            row["dividend_partition_generation_id"] = matching[0]["generation_id"]
        else:
            row["dividend_partition_generation_id"] = None
    report = {
        "record_version": 1,
        "kind": "first_observation_cash_exdate_reconciliation",
        "status": "retrospective_diagnostic_only",
        "historical_vendor_vintage_verified": False,
        "tdx_audit_generation_id": archive_generation,
        "tdx_audit_manifest_sha256": hashlib.sha256(canonical_json(archive)).hexdigest(),
        "dividend_partition_bindings": bindings,
        "dividend_partition_set_sha256": sha256_json(bindings),
        "rows": rows,
        "summary": {
            "difference_count": len(rows),
            "cash_ex_date_consistent": sum(row["status"] == "cash_ex_date_consistent" for row in rows),
            "unresolved": sum(row["status"] != "cash_ex_date_consistent" for row in rows),
        },
    }
    report["generation_id"] = sha256_json(report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, required=True)
    parser.add_argument("--archive-generation", required=True)
    parser.add_argument("--dividends-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    report = audit(args.archive_root, args.archive_generation, args.dividends_root)
    content = canonical_json(report) + b"\n"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.out.is_symlink():
        raise ContractError("dividend diagnostic output must not be a symlink")
    if args.out.exists():
        if args.out.read_bytes() != content:
            raise ContractError("immutable dividend diagnostic output already has different content")
    else:
        staging = args.out.with_name(f".{args.out.name}.staging-{uuid.uuid4().hex}")
        try:
            with staging.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(staging, args.out)
            except FileExistsError:
                if args.out.is_symlink() or args.out.read_bytes() != content:
                    raise ContractError("immutable dividend diagnostic output already has different content")
            fsync_dir(args.out.parent)
        finally:
            staging.unlink(missing_ok=True)
    print(json.dumps({
        "generation_id": report["generation_id"], "out": str(args.out),
        "summary": report["summary"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
